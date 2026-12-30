"""The rewards agent: collects free voucher codes from coupon websites once a day (`manage.py fetch_reward_codes`).

For each coupon website (SOURCES) and each shop it opens the shop's coupon page, reads the codes with that
website's reader (one small function per website, because every website lays its page out differently) and
saves them as RewardOffer rows for the website's country, so they show on the rewards page (rewards.py) only to
people in that country:

* India (GrabOn, CouponzGuru): the shops in STORES.
* Other countries (ATOLLS_SITES: Coupons.com and CupoNation; ATOLLS_OFFER_SITES: the same company's websites in
  its other layout, for Europe and Mexico): one reader per layout. Their shops aren't listed here:
  each day the agent takes the website's most popular shops (SHOPS_PER_SITE) from its main coupon page.
  Poland (KuponCode.pl) has one page with every shop's codes.
  The Philippines (SPOT.ph), Greece (Kouponakis.gr) and the Gulf + Egypt (the coupon.ae network:
  COUPONNET_SITES) work the same way, each with its own reader.

* no duplicates: one row per shop + code, whichever website found it; a code seen again is updated (and gets
  that website's country too, when another country's website lists the same code; each country keeps the title
  from its own website, so Bahrain reads BHD and Qatar QAR).
* every code shown is checked every day: shops that left a website's popular list are read again as long as we
  show codes of theirs (known_shops).
* a code gone from every page that was read today is switched off, and so are expired codes and codes no page
  has shown for STALE_AFTER (their page is gone, or the website can't be read any more).
* codes the AIDL team added by hand (source "") are never changed.
* codes made for the coupon website itself (GRABX15, GURUNHK…) are left out: they rarely work from our page.
* a page that can't be read (site down, blocked, new layout) changes nothing for that shop that day, and the report
  says so: a website whose readers find 0 codes needs its reader looked at.

Only websites whose robots.txt allows these pages are used, with a pause between pages of one website (the
websites are read side by side, each one page at a time).
"""

from __future__ import annotations

import html
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import requests
from django.utils import timezone as django_timezone

from .models import RewardOffer

logger = logging.getLogger(__name__)

PER_STORE = 10  # codes kept per shop and website: the websites list their best codes first
SHOPS_PER_SITE = 12  # shops read each day on a website that picks its own popular shops (ATOLLS_SITES)
MAX_AGE_DAYS = 30  # on websites that say when they last checked a code: older ones are left out
STALE_AFTER = timedelta(hours=36)  # a code not seen for longer is hidden: one missed day is fine, two are not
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
    brand: str = ""  # the shop's name, when the page gives it (else the STORES name)
    link: str = ""  # the shop's own website, when the page gives it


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
    # A website that picks its own shops: its main coupon page, read first to find today's popular shops,
    # and the function that finds them there (main page html → shop page slugs, most popular first).
    index: str = ""
    find_shops: callable = field(default=None, repr=False)
    max_shops: int = 0  # shops read each day there; 0 = SHOPS_PER_SITE
    shops: tuple[str, ...] = ()  # a fixed list of its shop pages, instead of STORES or a main page
    max_codes: int = 0  # codes kept per page; 0 = PER_STORE (more when one page lists every shop's codes)

    def site_tied(self, code: str) -> bool:
        code = code.upper()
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
    """A real copy-and-paste code: letters and digits, no "Get deal" / "Siehe Details" / placeholders.
    Mixed case only with a capital and a digit in it ("Comeback10"): plain words ("Newsletter") and people's
    own referral codes ("bensaraa1218") are left out."""
    return (bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{2,31}", code)) and code.upper() not in {"TEMPLATE", "NOCODE"}
            and (code.isupper() or (any(ch.isdigit() for ch in code) and any(ch.isupper() for ch in code))))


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


def _page_data(page: str) -> str:
    """The data a Next.js page carries for the browser (self.__next_f.push([1, "…"]) pieces), joined."""
    out = []
    for m in re.finditer(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)', page):
        try:
            out.append(json.loads(m.group(1)))
        except ValueError:
            continue
    return "".join(out)


def _atolls_vouchers(page: str) -> list[dict]:
    """Every "voucher" object in the page's data, once each, in page order."""
    data, decoder, seen, out = _page_data(page), json.JSONDecoder(), set(), []
    for m in re.finditer(r'"voucher":\s*\{', data):
        try:
            v, _ = decoder.raw_decode(data, m.end() - 1)
        except ValueError:
            continue
        if not isinstance(v, dict):
            continue
        key = v.get("idPool") or v.get("code") or len(out)
        if key not in seen:
            seen.add(key)
            out.append(v)
    return out


def _obj(value) -> dict:
    """value when it is an object; {} otherwise (the page data sometimes holds a reference like "$12" instead)."""
    return value if isinstance(value, dict) else {}


def _iso_day(text) -> datetime | None:
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")) if isinstance(text, str) and text else None
    except ValueError:
        return None


def read_atolls(page: str) -> list[Found]:
    """Pepper sites (mydealz, hotukdeals, Dealabs…), Coupons.com and CupoNation: one layout. A shop page carries
    its offers as "voucher" objects: voucherType 0 = a code to copy (1 = a deal with no code, 5 = a code made
    for each visitor). Codes exclusive to the coupon website are left out, like GrabOn's own codes, and so are
    ones that haven't started yet."""
    now = datetime.now(timezone.utc)
    vouchers = _atolls_vouchers(page)
    # The page's own shop: the one most offers are for (a shop page also shows a few offers from other shops).
    names = [_clean(_obj(v.get("retailer")).get("name") or "") for v in vouchers]
    shop = max(set(names), key=names.count) if names else ""
    out = []
    for v, name in zip(vouchers, names):
        if name != shop or v.get("voucherType") != 0 or v.get("exclusiveVoucher") or not v.get("published", True):
            continue
        starts = _iso_day(v.get("startTime"))
        if starts and starts > now:
            continue
        code, title = v.get("code"), v.get("title")
        if isinstance(code, str) and isinstance(title, str):
            out.append(Found(_clean(code), _clean(title), _iso_day(v.get("endTime")), name))
    return out


def atolls_shops(page: str) -> list[str]:
    """The shops a main coupon page shows, most popular first: each offer's shop page (landingPage.url)."""
    out = []
    for v in _atolls_vouchers(page):
        url = _obj(_obj(v.get("retailer")).get("landingPage")).get("url") or ""
        url = url if isinstance(url, str) else ""
        if url and url not in out and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./_-]{0,120}", url):
            out.append(url)
    return out


def _atolls_offers(page: str) -> list[dict]:
    """The same company's other layout (Radins, Kortingscode.nl, FOCUS Gutscheine…): every offer object in the
    page's data (one with a "code", a "title" and a "retailer"), once each, in page order. Main pages carry the
    data in one __NEXT_DATA__ script, shop pages in "id:json" rows (which can follow a text row directly, without
    a new line); what isn't JSON is skipped."""
    seen, out = set(), []

    def walk(o):
        if isinstance(o, dict):
            if isinstance(o.get("retailer"), dict) and isinstance(o.get("title"), str) and "code" in o:
                key = o.get("idPool") or (o["title"], str(o["code"]))
                if key not in seen:
                    seen.add(key)
                    out.append(o)
                return
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    whole = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    texts = [(whole.group(1), 0)] if whole else []
    data = _page_data(page)
    texts += [(data, m.end()) for m in re.finditer(r'(?<!["0-9a-f])[0-9a-f]+:(?=\["\$|\[\[|\[\{|\{")', data)]
    for text, start in texts:
        try:
            row, _ = json.JSONDecoder().raw_decode(text, start)
        except ValueError:
            continue
        walk(row)
    return out


def _own_site(url) -> str:
    """The shop's own address from the page ("http://www.kiwoko.com/", "https://www.lg.com/fr"), as https; ""
    when anything but a country or language follows it (it may be a tracking or affiliate link: "…/sec/33ieS8g")."""
    m = re.fullmatch(r"https?://([a-z0-9.-]+\.[a-z]{2,}(?:/[a-z]{2}(?:[-_][a-zA-Z]{2})?)?/?)", url.strip()) if isinstance(url, str) else None
    return f"https://{m.group(1)}" if m and len(url) <= 150 else ""


def read_atolls_offers(page: str) -> list[Found]:
    """Shop pages in that other layout: type "code" = a code to copy. Only the page's own shop, and no codes that
    are exclusive to the coupon website or expired."""
    offers = _atolls_offers(page)
    names = [_clean(o["retailer"].get("name") or "") for o in offers]
    shop = max(set(names), key=names.count) if names else ""
    return [Found(_clean(o["code"]), _clean(o["title"]), _iso_day(o.get("endTime")), name,
                  _own_site(o["retailer"].get("merchantUrl")))
            for o, name in zip(offers, names)
            if name == shop and o.get("type") == "code" and isinstance(o["code"], str)
            and not o.get("isExclusive") and not o.get("isExpired")]


def atolls_offer_shops(page: str) -> list[str]:
    """The shops a main page in that other layout shows offers for, in order (retailer.rlpUrl)."""
    out = []
    for o in _atolls_offers(page):
        url = o["retailer"].get("rlpUrl")
        url = url.lstrip("/") if isinstance(url, str) else ""
        if url and url not in out and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./_-]{0,120}", url):
            out.append(url)
    return out


def shop_link(slug: str) -> str:
    """The shop's own website when the coupon page's address names it ("very.co.uk", mydealz's "otto-de");
    else "" (the rewards page then shows the code without a "Use it on" link). Never the coupon website's link."""
    slug = slug.rsplit("/", 1)[-1]
    if re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", slug):
        return f"https://{slug}"
    m = re.fullmatch(r"([a-z0-9-]+)-(de|com|at|ch|nl|pl|fr|es|it|se)", slug)
    return f"https://www.{m.group(1)}.{m.group(2)}" if m else ""


def _page_objects(page: str, key: str) -> list[dict]:
    """Every `key` object ("offer") in a Next.js page's data, once each (by id), in page order."""
    data, decoder, seen, out = _page_data(page), json.JSONDecoder(), set(), []
    for m in re.finditer(r'"' + key + r'":\s*\{', data):
        try:
            v, _ = decoder.raw_decode(data, m.end() - 1)
        except ValueError:
            continue
        if isinstance(v, dict) and v.get("id", len(out)) not in seen:
            seen.add(v.get("id", len(out)))
            out.append(v)
    return out


def read_spot(page: str) -> list[Found]:
    """SPOT.ph Coupons (Philippines): each offer is an "offer" object; offerType.key "code" with a real code
    (many say "No code required"). No end dates are given: a code stays until it leaves the page."""
    offers = _page_objects(page, "offer")
    names = [_clean(_obj(o.get("merchant")).get("name") or "") for o in offers]
    shop = max(set(names), key=names.count) if names else ""
    out = []
    for o, name in zip(offers, names):
        code, title = o.get("code"), o.get("headline")
        if (name == shop and _obj(o.get("offerType")).get("key") == "code" and not o.get("isExclusive")
                and isinstance(code, str) and isinstance(title, str) and _valid_code(_clean(code))):
            out.append(Found(_clean(code), _clean(title), None, name))
    return out


def spot_shops(page: str) -> list[str]:
    """The shops SPOT.ph's main page shows offers for, in order ("shein", "airasia.com")."""
    out = []
    for o in _page_objects(page, "offer"):
        route = _obj(o.get("merchant")).get("route")
        slug = route.strip("/") if isinstance(route, str) else ""
        if slug and slug not in out and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}", slug):
            out.append(slug)
    return out


def _kouponakis_offers(page: str) -> list[dict]:
    """Kouponakis.gr: every offer object in the page's data ({"id", "slug", "storeName", "code", …}), once each."""
    data, decoder, seen, out = _page_data(page), json.JSONDecoder(), set(), []
    for m in re.finditer(r'\{"id":"\d+","slug":"', data):
        try:
            o, _ = decoder.raw_decode(data, m.start())
        except ValueError:
            continue
        if o.get("storeSlug") and o["id"] not in seen:
            seen.add(o["id"])
            out.append(o)
    return out


def _kouponakis_code(o: dict) -> bool:
    """An offer with a code that works now (type "code"; the pages list ended ones too, status "expired").
    Random-looking ones ("E78E91A0", ten a day for one shop) work for one person only: left out."""
    starts = _iso_day(o.get("startsAt"))
    if re.fullmatch(r"(?=.*\d)(?=.*[A-F])[0-9A-F]{8}", str(o.get("code") or "")):
        return False
    return (o.get("type") == "code" and o.get("status") == "active" and isinstance(o.get("code"), str)
            and isinstance(o.get("title"), str) and not (starts and starts > datetime.now(timezone.utc)))


def read_kouponakis(page: str) -> list[Found]:
    """Kouponakis.gr (Greece): a shop page's working codes. Every offer names its own shop, so one from another
    shop on the page is saved under its real name."""
    return [Found(_clean(o["code"]), _clean(o["title"]), _iso_day(o.get("expiresAt")), _clean(o.get("storeName") or ""),
                  _own_site(o.get("storeUrl")))
            for o in _kouponakis_offers(page) if _kouponakis_code(o)]


def kouponakis_shops(page: str) -> list[str]:
    """The shops on the main coupon page, the ones with a working code first (most offers there have none)."""
    out = []
    for o in sorted(_kouponakis_offers(page), key=lambda o: not _kouponakis_code(o)):
        slug = o["storeSlug"]
        if slug not in out and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}", slug):
            out.append(slug)
    return out


def _dotted_day(text: str) -> datetime | None:
    """"31.12.2026" → the end of that day; None if unreadable."""
    try:
        return datetime.strptime((text or "").strip(), "%d.%m.%Y").replace(hour=23, minute=59, second=59, tzinfo=timezone.utc)
    except ValueError:
        return None


def read_kuponcode(page: str) -> list[Found]:
    """KuponCode.pl (Poland): one page lists every shop's codes, each an <article class="cp"> with the day the
    website last read it at the shop ("Odczyt 16.12.2026"). Left out: codes from its own partner programmes
    (marked "Reklama" / "z programu partnerskiego") and ones it hasn't checked for MAX_AGE_DAYS."""
    oldest, out = datetime.now(timezone.utc) - timedelta(days=MAX_AGE_DAYS), []
    for card in re.findall(r'<article class="cp".*?</article>', page, re.S):
        code = re.search(r'data-code="([^"]*)"', card)
        title = re.search(r'class="cp-title">(.*?)</p>', card, re.S)
        shop = re.search(r'class="cp-store"[^>]*>([^<]*)<', card)
        checked = re.search(r'class="cp-src">.*?(\d{2}\.\d{2}\.\d{4})', card, re.S)
        checked = _dotted_day(checked.group(1)) if checked else None
        if not (code and title and shop and checked) or checked < oldest or "tg-ad" in card or "partnersk" in card:
            continue
        ends = re.search(r'data-until="([^"]*)"', card)
        out.append(Found(_clean(code.group(1)), _clean(re.sub(r"<[^>]+>", "", title.group(1))),
                         _dotted_day(ends.group(1)) if ends else None, _clean(shop.group(1))))
    return out


def _couponnet_offers(page: str) -> list[dict]:
    """coupon.ae / coupon.bh / coupon.sa…: every offer button's data-… values, in page order."""
    out = []
    for tag in re.findall(r'<(?:a|div)\s[^>]*\bdata-code="[^"]*"[^>]*>', page):
        d = dict(re.findall(r'data-([a-z-]+)="([^"]*)"', tag))
        kind = re.search(r'data-coupon-type="?([a-z_]+)', tag)
        d["coupon-type"] = kind.group(1) if kind else ""
        out.append(d)
    return out


def _tidy_amounts(title: str) -> str:
    """"QAR 1,005.7640" → "QAR 1,005.76": the coupon.ae network's typos. Three decimals stay (BHD, KWD, OMR)."""
    return re.sub(r"\b((?:AED|BHD|KWD|QAR|SAR|EGP|OMR)\s?\d[\d,]*\.\d{2})\d{2,}", r"\1", title)


def read_couponnet(page: str) -> list[Found]:
    """The coupon.ae network (UAE, Bahrain, Kuwait, Qatar, Saudi, Egypt): each offer's button carries
    data-code, -title, -store and -coupon-type ("no_coupon" = a deal). Only the page's own shop (the store
    most offers are for); no end dates are given, so a code stays until it leaves the page."""
    offers = _couponnet_offers(page)
    names = [_clean(o.get("store", "")) for o in offers]
    shop = max(set(names), key=names.count) if names else ""
    return [Found(_clean(o.get("code", "")), _tidy_amounts(_clean(o.get("title", ""))), None, name)
            for o, name in zip(offers, names)
            if name == shop and o.get("coupon-type") != "no_coupon" and o.get("code")]


def couponnet_shops(page: str) -> list[str]:
    """The shops a coupon.ae-network main page shows offers for, in order ("noon", "booking.com")."""
    out = []
    for o in _couponnet_offers(page):
        slug = o.get("store-url", "").rstrip("/").rsplit("/", 1)[-1]
        if slug and slug not in out and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}", slug):
            out.append(slug)
    return out


# The coupon.ae network: one website per country, same layout and reader.
COUPONNET_SITES = [("Coupon.ae", "AE", "coupon.ae"), ("Coupon.bh", "BH", "coupon.bh"),
                   ("Coupon.com.kw", "KW", "coupon.com.kw"), ("Coupon.qa", "QA", "coupon.qa"),
                   ("Coupon.sa", "SA", "coupon.sa"), ("Coupon.com.eg", "EG", "coupon.com.eg")]
# Their own codes (CAE, CBH, CKSA, UBCAE5…) are KEPT, unlike GrabOn's: the shops give them to the website to
# use at checkout, they work for anyone, and they are most of the codes there (AIDL's choice, 2026-12-22).

# Codes made for these coupon websites themselves ("cuponation20dez", "8HUKDEXP2026"): left out, like GrabOn's.
ATOLLS_OWN_MARKS = ("CUPONATION", "MYDEALZ", "HUKD", "HOTUK", "DEALABS", "PEPPER", "CHOLLO", "PROMODESC",
                    "COUPONSCOM", "PREISJ", "ATOLLS", "RADINS", "KORTINGSCODE")

# Countries outside India: (website name, country, shop page with {slug}, main coupon page). Same reader.
# The Pepper communities (mydealz, hotukdeals, Dealabs, Chollometro, Pepper NL/PL, Pepperdeals.se,
# Promodescuentos) were here until 2026-12-24: they refuse our servers (403 on Render and Contabo), so
# ATOLLS_OFFER_SITES replaced them (Poland: KuponCode.pl since 2026-12-28).
ATOLLS_SITES = [
    ("Coupons.com", "US", "https://www.coupons.com/{slug}", "https://www.coupons.com/"),
    ("CupoNation AU", "AU", "https://www.cuponation.com.au/{slug}", "https://www.cuponation.com.au/"),
    ("CupoNation NZ", "NZ", "https://www.cuponation.co.nz/{slug}", "https://www.cuponation.co.nz/"),
    ("CupoNation SG", "SG", "https://www.cuponation.com.sg/{slug}", "https://www.cuponation.com.sg/"),
    ("CupoNation MY", "MY", "https://www.cuponation.com.my/{slug}", "https://www.cuponation.com.my/"),
    ("CupoNation ID", "ID", "https://www.cuponation.co.id/{slug}", "https://www.cuponation.co.id/"),
    ("CupoNation IT", "IT", "https://www.cuponation.it/{slug}", "https://www.cuponation.it/"),
    ("CupoNation BR", "BR", "https://www.cuponation.com.br/{slug}", "https://www.cuponation.com.br/"),
]

# The same company's websites in its other layout (read_atolls_offers), same columns.
ATOLLS_OFFER_SITES = [
    ("FOCUS Gutscheine", "DE", "https://gutscheine.focus.de/{slug}", "https://gutscheine.focus.de/"),
    ("CupoNation UK", "GB", "https://www.cuponation.co.uk/{slug}", "https://www.cuponation.co.uk/"),
    ("Radins", "FR", "https://www.radins.com/{slug}", "https://www.radins.com/code-promo/"),
    ("CupoNation ES", "ES", "https://www.cuponation.es/{slug}", "https://www.cuponation.es/"),
    ("Kortingscode.nl", "NL", "https://www.kortingscode.nl/{slug}", "https://www.kortingscode.nl/"),
    ("CupoNation SE", "SE", "https://www.cuponation.se/{slug}", "https://www.cuponation.se/"),
    ("CupoNation MX", "MX", "https://www.cuponation.com.mx/{slug}", "https://www.cuponation.com.mx/"),
]

SOURCES = [
    Source("GrabOn", "IN", "https://www.grabon.in/{slug}-coupons/", read_grabon,
           own_marks=("GRAB", "GRB", "GON"), own_prefixes=("GB",)),
    Source("CouponzGuru", "IN", "https://www.couponzguru.com/{slug}-coupons/", read_couponzguru,
           own_marks=("GURU", "CGU", "CZG"), own_prefixes=("CZ", "CG")),
] + [Source(name, country, page, read_atolls, index=index, own_marks=ATOLLS_OWN_MARKS)
      for name, country, page, index in ATOLLS_SITES] + [
    Source(name, country, page, read_atolls_offers, index=index, find_shops=atolls_offer_shops,
           own_marks=ATOLLS_OWN_MARKS) for name, country, page, index in ATOLLS_OFFER_SITES] + [
    Source("SPOT.ph", "PH", "https://coupons.spot.ph/{slug}", read_spot, index="https://coupons.spot.ph/",
           find_shops=spot_shops, own_marks=("SPOT",)),
    Source("Kouponakis.gr", "GR", "https://kouponakis.gr/katastima/{slug}", read_kouponakis,
           index="https://kouponakis.gr/kouponia", find_shops=kouponakis_shops, own_marks=("KOUPONAK", "KUPLIO"),
           max_shops=30),  # Greece's only website, so more of its shops (KUPLIO13… are another website's codes)
    Source("KuponCode.pl", "PL", "https://kuponcode.pl/{slug}/", read_kuponcode, shops=("kody-rabatowe",), max_codes=80,
           own_marks=("KUPONCODE",)),
] + [Source(name, country, f"https://{host}/{{slug}}", read_couponnet, index=f"https://{host}/",
            find_shops=couponnet_shops) for name, country, host in COUPONNET_SITES]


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
    the first PER_STORE (or the website's max_codes)."""
    seen, out = set(), []
    for f in found:
        if not _valid_code(f.code) or not f.title or f.code in seen or (f.ends_on and f.ends_on <= now):
            continue
        if source and source.site_tied(f.code):
            continue
        seen.add(f.code)
        out.append(f)
    return out[:source.max_codes if source and source.max_codes else PER_STORE]


def save(source: Source, slug: str, found: list[Found], now: datetime) -> tuple[int, int]:
    """Save one page's codes. Returns (added, updated)."""
    added = updated = 0
    for f in found:
        brand, shop = STORES[slug] if slug in STORES and not source.index else (f.brand, f.link or shop_link(slug))
        if not brand:
            continue
        row = RewardOffer.objects.filter(brand__iexact=brand, code__iexact=f.code).first()
        if row is None:
            RewardOffer.objects.create(brand=brand, code=f.code, title=f.title[:120], link=shop,
                                       countries=source.country, titles={source.country: f.title[:120]},
                                       ends_at=f.ends_on, is_active=True,
                                       source=source.name, source_url=source.url(slug), last_seen_at=now)
            added += 1
        elif row.source:  # the agent's own row: keep it up to date
            countries = [c for c in row.countries.split(",") if c]
            if source.country not in countries:  # the same code on another country's website
                countries.append(source.country)
            row.title, row.ends_at, row.last_seen_at, row.is_active = f.title[:120], f.ends_on, now, True
            row.countries = ",".join(countries)
            row.titles = {**(row.titles or {}), source.country: f.title[:120]}  # each country keeps its own
            row.save(update_fields=["title", "titles", "ends_at", "last_seen_at", "is_active", "countries", "updated_at"])
            updated += 1
        # else: added by the AIDL team by hand: left as it is
    return added, updated


def switch_off_gone(read: set[tuple[str, str]], started: datetime) -> int:
    """The agent's codes for the shops read today (shop name, country) that no page showed today: no longer
    offered. By country, so a shop read in one country doesn't switch off its codes in another."""
    gone = 0
    for brand, country in read:
        rows = RewardOffer.objects.filter(is_active=True, brand=brand, last_seen_at__lt=started).exclude(source="")
        ids = [r.pk for r in rows if country in r.countries.split(",")]
        gone += RewardOffer.objects.filter(pk__in=ids).update(is_active=False)
    return gone


def switch_off_expired(now: datetime) -> int:
    """The agent's codes past their end date. (The rewards page hides them from that moment anyway.)"""
    return RewardOffer.objects.filter(is_active=True, ends_at__lte=now).exclude(source="").update(is_active=False)


def switch_off_stale(now: datetime) -> int:
    """The agent's codes no page has shown for STALE_AFTER: we can't tell whether they still work."""
    return (RewardOffer.objects.filter(is_active=True, last_seen_at__lt=now - STALE_AFTER)
            .exclude(source="").update(is_active=False))


def known_shops(sources: list[Source], now: datetime) -> dict[str, dict[str, set[str]]]:
    """The shop pages behind the codes we show now, for the websites that pick their own shops:
    {website name: {shop page: its shop names}}. Read again even when they aren't popular any more."""
    picking = {s.name: s for s in sources if s.index}
    out: dict[str, dict[str, set[str]]] = {name: {} for name in picking}
    for o in RewardOffer.objects.filter(is_active=True, source__in=list(picking)).order_by("source_url"):
        start, end = picking[o.source].page.split("{slug}")
        url = o.source_url
        if (o.ends_at and o.ends_at <= now) or not (url.startswith(start) and url.endswith(end)):
            continue
        slug = url[len(start):len(url) - len(end)]
        if slug:
            out[o.source].setdefault(slug, set()).add(o.brand)
    return out


def shops_for(source: Source, stores: list[str] | None) -> list[str] | None:
    """The shop pages to read on this website today; None when its main page can't be read."""
    if source.shops:
        return list(source.shops)
    if not source.index:
        return stores or list(STORES)
    page = fetch(source.index)
    return None if page is None else (source.find_shops or atolls_shops)(page)[:source.max_shops or SHOPS_PER_SITE]


def collect(source: Source, stores: list[str] | None, started: datetime, pause: float,
            known: dict[str, set[str]] | None = None) -> tuple[dict, list]:
    """Read one website (one page at a time, with a pause): (its report, [(shop page, codes picked)]).
    `known`: shop pages to read as well when they aren't among today's shops (known_shops)."""
    site = {"pages": 0, "failed": [], "codes": 0}
    pages: list[tuple[str, list[Found]]] = []
    try:
        slugs = shops_for(source, stores)
    except Exception:  # a main page in a new layout mustn't stop the other websites
        logger.exception("rewards agent: %s main page could not be read", source.name)
        slugs = None
    if slugs is None:
        site["failed"].append("main page")
        return site, pages
    again = {slug: brands for slug, brands in (known or {}).items() if slug not in slugs}
    for i, slug in enumerate([*slugs, *again]):
        if (i or source.index) and pause:
            time.sleep(pause)
        page = fetch(source.url(slug))
        if page is None:
            site["failed"].append(slug)
            continue
        try:
            found = source.read(page)
            if slug in again:  # a shop page that is gone may lead to another page: only this shop's codes count
                found = [f for f in found if f.brand in again[slug]]
            found = pick(found, started, source)
        except Exception:  # a reader that breaks on a new layout mustn't stop the others
            logger.exception("rewards agent: %s reader failed on %s", source.name, slug)
            site["failed"].append(slug)
            continue
        site["pages"] += 1
        site["codes"] += len(found)
        pages.append((slug, found))
    return site, pages


def run(sources: list[Source] | None = None, stores: list[str] | None = None, pause: float = PAUSE_SECONDS) -> dict:
    """Read every website's page for every shop, save the codes, switch off the ones gone. Returns a report:
    {"added", "updated", "switched_off", "sites": {name: {"pages", "failed", "codes"}}}.
    `stores` limits India's websites to those STORES shops (the others pick their own shops)."""
    everything = not sources and not stores
    sources = sources or SOURCES
    started = django_timezone.now()
    known = known_shops(sources, started)
    report = {"added": 0, "updated": 0, "switched_off": 0, "sites": {}}
    read: set[tuple[str, str]] = set()
    with ThreadPoolExecutor(max_workers=min(8, len(sources))) as pool:  # websites side by side
        results = list(pool.map(lambda s: collect(s, stores, started, pause, known.get(s.name)), sources))
    for source, (site, pages) in zip(sources, results):  # saving stays on this thread (one database connection)
        report["sites"][source.name] = site
        for slug, found in pages:
            if found:  # a page with no codes at all is more likely a new layout than a shop with none
                brands = {STORES[slug][0]} if slug in STORES and not source.index else {f.brand for f in found}
                read |= {(b, source.country) for b in brands if b}
            added, updated = save(source, slug, found, started)
            report["added"] += added
            report["updated"] += updated
    report["switched_off"] = switch_off_gone(read, started) + switch_off_expired(started)
    if everything:  # a run of some websites or shops says nothing about the others
        report["switched_off"] += switch_off_stale(started)
    return report
