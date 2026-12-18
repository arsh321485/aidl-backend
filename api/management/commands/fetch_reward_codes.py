"""Daily job: collect free voucher codes from the coupon websites into the rewards page (api/reward_sources.py).

Run once a day by the server's scheduler (cron):  python manage.py fetch_reward_codes
Try one shop only:                                 python manage.py fetch_reward_codes --store myntra
"""

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Collect free voucher codes from the coupon websites for the rewards page"

    def add_arguments(self, parser):
        parser.add_argument("--store", action="append", help="only this shop (a key of STORES); can repeat")

    def handle(self, *args, **options):
        from api.reward_sources import STORES, run

        stores = options.get("store")
        unknown = [s for s in stores or [] if s not in STORES]
        if unknown:
            self.stderr.write(f"Unknown shop(s): {', '.join(unknown)}. Known: {', '.join(STORES)}")
            return
        report = run(stores=stores)
        for name, site in report["sites"].items():
            line = f"{name}: {site['pages']} pages read, {site['codes']} codes"
            if site["failed"]:
                line += f"; could not read: {', '.join(site['failed'])}"
            if site["pages"] and not site["codes"]:
                line += "  ⚠ no codes found: the website may have changed its layout"
            self.stdout.write(line)
        self.stdout.write(f"Added {report['added']}, updated {report['updated']}, "
                          f"switched off {report['switched_off']}")
