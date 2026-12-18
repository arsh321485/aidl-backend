"""The rewards agent: collects free voucher codes from coupon websites once a day (`manage.py fetch_reward_codes`).

For each coupon website (SOURCES) and each shop (STORES) it opens the shop's coupon page, reads the codes with
that website's reader (one small function per website, because every website lays its page out differently)
and saves them as RewardOffer rows for the website's country, so they show on the rewards page (rewards.py):

* no duplicates: one row per shop + code, whichever website found it; a code seen again is updated.
* a code gone from every page that was read today is switched off; expired codes disappear by their end date.
* codes the AIDL team added by hand (source "") are never changed.
* codes made for the coupon website itself (GRABX15, GURUNHK…) are left out: they rarely work from our page.
* a page that can't be read (site down, blocked, new layout) changes nothing for that shop, and the report says
  so: a website whose readers find 0 codes needs its reader looked at.

Only websites whose robots.txt allows these pages are used, with a pause between pages.
"""

from __future__ import annotations

import html
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import requests
from django.utils import timezone as django_timezone

from .models import RewardOffer

logger = logging.getLogger(__name__)

PER_STORE = 10  # codes kept per shop and website: the websites list their best codes first
PAUSE_SECONDS = 2.0  # between pages, to be polite to the websites
TIMEOUT = 25
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0 Safari/537.36")
IST = timezone(timedelta(hours=5, minutes=30))

# The shops whose codes we collect: page slug on the coupon websites → (name shown, the shop's own website).
# The "Use it on …" link goes to the shop itself, never through the coupon website (no affiliate links).
STORES: dict[str, tuple[str, str]] = {
    "amazon": ("Amazon India", "https://www.amazon.in"),
    "flipkart": ("Flipkart", "https://www.flipkart.com"),
    "myntra": ("Myntra", "https://www.myntra.com"),
    "ajio": ("AJIO", "https://www.ajio.com"),
    "nykaa": ("Nykaa", "https://www.nykaa.com"),
    "tatacliq": ("Tata CLiQ", "https://www.tatacliq.com"),
    "firstcry": ("FirstCry", "https://www.firstcry.com"),
    "pharmeasy": ("PharmEasy", "https://pharmeasy.in"),
    "healthkart": ("HealthKart", "https://www.healthkart.com"),
    "croma": ("Croma", "https://www.croma.com"),
    "lenskart": ("Lenskart", "https://www.lenskart.com"),
    "makemytrip": ("MakeMyTrip", "https://www.makemytrip.com"),
}


@dataclass
class Found:
    """One code read from a page."""
    code: str
    title: str
    ends_on: datetime | None = None  # end of the last valid day; None = no date given


@dataclass
class Source:
    name: str  # "GrabOn"
    country: str  # deal_sites.COUNTRIES code the codes are for
    page: str  # the shop's coupon page, {slug} = STORES key
    read: callable = field(repr=False)  # html → list[Found]
    # Codes made for the coupon website itself (e.g. GRABX15, GURUNHK): they usually only work after
    # clicking that website's own link, so they'd fail from our page. Left out when the code contains one.
    own_marks: tuple[str, ...] = ()
    own_prefixes: tuple[str, ...] = ()

    def site_tied(self, code: str) -> bool:
        return any(m in code for m in self.own_marks) or code.startswith(self.own_prefixes)

    def url(self, slug: str) -> str:
        return self.page.format(slug=slug)


# ---------- dates ----------

_MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                      "dec"], start=1)}


def parse_day(text: str) -> datetime | None:
    """"Dec 31, 2026 (THU)", "25 Dec 2026" or "Dec 27, 2026" → the end of that day in India; None if unreadable."""
    text = (text or "").strip()
    m = re.search(r"([A-Za-z]{3})[a-z]*\.? (\d{1,2}),? (\d{4})", text)
    if m:
        mon, day, year = m.group(1), m.group(2), m.group(3)
    else:
        m = re.search(r"(\d{1,2}) ([A-Za-z]{3})[a-z]*\.?,? (\d{4})", text)
        if not m:
            return None
        day, mon, year = m.group(1), m.group(2), m.group(3)
    month = _MONTHS.get(mon.lower())
    if not month:
        return None
    try:
        return datetime(int(year), month, int(day), 23, 59, 59, tzinfo=IST)
    except ValueError:
        return None


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(text or "")).strip()


def _valid_code(code: str) -> bool:
    """A real copy-and-paste code: letters and digits, no "Get deal" / placeholders."""
    return bool(re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{2,31}", code)) and code not in {"TEMPLATE", "NOCODE"}


# ---------- one reader per website ----------

def read_grabon(page: str) -> list[Found]:
    """GrabOn: each offer is a <div class="gc-box" data-type="cp|dl">; "cp" = coupon with a data-code."""
    out = []
    for box in page.split('<div class="gc-box')[1:]:
        head = box[:box.find(">")]
        if 'data-type="cp"' not in head or 'data-gcpn-type="Expired"' in head:  # "dl" = an offer with no code
            continue
        code = re.search(r'data-code="([^"]*)"', box)
        title = re.search(r'<p class="title"\s*>([^<]+)', box)
        ends = re.search(r"Valid Till:\s*([^<]+)<", box)
        if code and title:
            out.append(Found(_clean(code.group(1)).upper(), _clean(title.group(1)),
                             parse_day(ends.group(1)) if ends else None))
    return out


def read_couponzguru(page: str) -> list[Found]:
    """CouponzGuru: each offer's button carries data-offer-code, -title, -entity-type and -valid-till."""
    out = []
    for tag in re.findall(r'<a [^>]*data-offer-code="[^"]*"[^>]*>', page):
        d = dict(re.findall(r'data-offer-([a-z-]+)="([^"]*)"', tag))
        if d.get("entity-type") != "coupon" or d.get("code-mode", "static") != "static":
            continue
        out.append(Found(_clean(d.get("code", "")).upper(), _clean(d.get("title", "")), parse_day(d.get("valid-till", ""))))
    return out


SOURCES = [
    Source("GrabOn", "IN", "https://www.grabon.in/{slug}-coupons/", read_grabon,
           own_marks=("GRAB", "GRB", "GON"), own_prefixes=("GB",)),
    Source("CouponzGuru", "IN", "https://www.couponzguru.com/{slug}-coupons/", read_couponzguru,
           own_marks=("GURU", "CGU", "CZG"), own_prefixes=("CZ", "CG")),
]


# ---------- fetching and saving ----------

def fetch(url: str) -> str | None:
    """The page's HTML, or None when it can't be read (error, blocked, not found)."""
    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "en-IN,en;q=0.9"},
                            timeout=TIMEOUT)
    except requests.RequestException as e:
        logger.warning("rewards agent: %s failed: %s", url, e)
        return None
    if resp.status_code != 200 or "Just a moment" in resp.text[:2000]:
        logger.warning("rewards agent: %s answered %s", url, resp.status_code)
        return None
    return resp.text


def pick(found: list[Found], now: datetime, source: Source | None = None) -> list[Found]:
    """The codes worth keeping from one page: valid ones not tied to the coupon website, each code once,
    the first PER_STORE."""
    seen, out = set(), []
    for f in found:
        if not _valid_code(f.code) or not f.title or f.code in seen or (f.ends_on and f.ends_on <= now):
            continue
        if source and source.site_tied(f.code):
            continue
        seen.add(f.code)
        out.append(f)
    return out[:PER_STORE]


def save(source: Source, slug: str, found: list[Found], now: datetime) -> tuple[int, int]:
    """Save one page's codes. Returns (added, updated)."""
    brand, shop = STORES[slug]
    added = updated = 0
    for f in found:
        row = RewardOffer.objects.filter(brand__iexact=brand, code__iexact=f.code).first()
        if row is None:
            RewardOffer.objects.create(brand=brand, code=f.code, title=f.title[:120], link=shop,
                                       countries=source.country, ends_at=f.ends_on, is_active=True,
                                       source=source.name, source_url=source.url(slug), last_seen_at=now)
            added += 1
        elif row.source:  # the agent's own row: keep it up to date
            row.title, row.ends_at, row.last_seen_at, row.is_active = f.title[:120], f.ends_on, now, True
            row.save(update_fields=["title", "ends_at", "last_seen_at", "is_active", "updated_at"])
            updated += 1
        # else: added by the AIDL team by hand: left as it is
    return added, updated


def switch_off_gone(brands: set[str], started: datetime) -> int:
    """The agent's codes for shops read today that no page showed today: no longer offered."""
    gone = RewardOffer.objects.filter(is_active=True, brand__in=brands).exclude(source="").filter(
        last_seen_at__lt=started)
    return gone.update(is_active=False)


def run(sources: list[Source] | None = None, stores: list[str] | None = None, pause: float = PAUSE_SECONDS) -> dict:
    """Read every website's page for every shop, save the codes, switch off the ones gone. Returns a report:
    {"added", "updated", "switched_off", "sites": {name: {"pages", "failed", "codes"}}}."""
    sources, stores = sources or SOURCES, stores or list(STORES)
    started = django_timezone.now()
    report = {"added": 0, "updated": 0, "switched_off": 0, "sites": {}}
    read_brands: set[str] = set()
    first = True
    for source in sources:
        site = report["sites"][source.name] = {"pages": 0, "failed": [], "codes": 0}
        for slug in stores:
            if not first and pause:
                time.sleep(pause)
            first = False
            page = fetch(source.url(slug))
            if page is None:
                site["failed"].append(slug)
                continue
            try:
                found = pick(source.read(page), started, source)
            except Exception:  # a reader that breaks on a new layout mustn't stop the others
                logger.exception("rewards agent: %s reader failed on %s", source.name, slug)
                site["failed"].append(slug)
                continue
            site["pages"] += 1
            site["codes"] += len(found)
            if found:  # a page with no codes at all is more likely a new layout than a shop with none
                read_brands.add(STORES[slug][0])
            added, updated = save(source, slug, found, started)
            report["added"] += added
            report["updated"] += updated
    report["switched_off"] = switch_off_gone(read_brands, started)
    return report
