"""Daily job: collect free voucher codes from the coupon websites into the rewards page (api/reward_sources.py).

Run once a day by the server's scheduler (cron):  python manage.py fetch_reward_codes
Try one shop only (India):                         python manage.py fetch_reward_codes --store myntra
Try some websites only:                            python manage.py fetch_reward_codes --source mydealz --source GrabOn
"""

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Collect free voucher codes from the coupon websites for the rewards page"

    def add_arguments(self, parser):
        parser.add_argument("--store", action="append", help="only this India shop (a key of STORES); can repeat")
        parser.add_argument("--source", action="append", help="only this website (a SOURCES name); can repeat")

    def handle(self, *args, **options):
        from api import rewards
        from api.reward_sources import SOURCES, STORES, run

        stores = options.get("store")
        unknown = [s for s in stores or [] if s not in STORES]
        if unknown:
            self.stderr.write(f"Unknown shop(s): {', '.join(unknown)}. Known: {', '.join(STORES)}")
            return
        names = {s.name.lower(): s for s in SOURCES}
        wanted = [n.lower() for n in options.get("source") or []]
        unknown = [n for n in wanted if n not in names]
        if unknown:
            self.stderr.write(f"Unknown website(s): {', '.join(unknown)}. Known: {', '.join(s.name for s in SOURCES)}")
            return
        report = run(sources=[names[n] for n in wanted] or None, stores=stores)
        for name, site in report["sites"].items():
            line = f"{name}: {site['pages']} pages read, {site['codes']} codes"
            if site["failed"]:
                line += f"; could not read: {', '.join(site['failed'])}"
            if site["pages"] and not site["codes"]:
                line += "  ⚠ no codes found: the website may have changed its layout"
            self.stdout.write(line)
        self.stdout.write(f"Added {report['added']}, updated {report['updated']}, "
                          f"switched off {report['switched_off']}")
        no_link = sorted({o.brand for o in rewards.current_offers() if o.source
                          and not all(rewards._offer(o, c)["link"] for c in o.countries.split(","))})
        if no_link:
            self.stdout.write(f"Shops with no website link (add them to api/shop_sites.py): {', '.join(no_link)}")
