"""Tests for the rewards agent (reward_sources.py): reading the coupon websites and saving codes without duplicates.
The pages are small copies of each website's layout; nothing is fetched from the internet."""

from datetime import datetime, timedelta
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from . import reward_sources as rs
from .models import RewardOffer

NEXT_YEAR = timezone.now().year + 1


def grabon_page(*boxes: tuple[str, str, str, str]) -> str:
    """(type "cp"/"dl", code, title, valid till) → a GrabOn shop page."""
    out = ['<div class="gmc-list">']
    for kind, code, title, till in boxes:
        out.append(f'<div class="gc-box banko" data-merchant="Myntra" data-type="{kind}" data-cpn-verified="True">'
                   f'<div class="gcbr go-cpn-show go-cpy" data-type="{kind}" data-code="{code}" >'
                   f'<p class="title" >{title}</p></div>'
                   + (f'<span aria-label="Expiry" data-content="expiry"> Valid Till: {till} </span>' if till else "")
                   + "</div>")
    return "".join(out) + "</div>"


def couponzguru_page(*offers: tuple[str, str, str, str]) -> str:
    """(entity type "coupon"/"deal", code, title, valid till) → a CouponzGuru shop page."""
    return "".join(f'<a href="/coupon/1/" class="x" data-offer-action="true" data-offer-entity-type="{kind}" '
                   f'data-offer-code-mode="static" data-offer-code="{code}" data-offer-title="{title}" '
                   f'data-offer-merchant-name="Myntra" data-offer-valid-till="{till}">UNLOCK</a>'
                   for kind, code, title, till in offers)


class ReadersTests(TestCase):
    def test_dates_in_both_layouts(self):
        for text in (f"Dec 31, {NEXT_YEAR} (THU)", f"31 Dec {NEXT_YEAR}", f"December 31, {NEXT_YEAR}"):
            day = rs.parse_day(text)
            self.assertEqual((day.year, day.month, day.day, day.hour), (NEXT_YEAR, 12, 31, 23), text)
        self.assertIsNone(rs.parse_day("Ongoing"))
        self.assertIsNone(rs.parse_day(""))

    def test_grabon_reads_coupons_and_skips_offers_without_a_code(self):
        found = rs.read_grabon(grabon_page(("cp", "MYNTRA300", "Extra Rs 300 OFF", f"Dec 31, {NEXT_YEAR} (THU)"),
                                           ("dl", "", "Flat 50% sale", ""),
                                           ("cp", "myntrasave", "25% &amp; more", "")))
        self.assertEqual([(f.code, f.title) for f in found], [("MYNTRA300", "Extra Rs 300 OFF"), ("MYNTRASAVE", "25% & more")])
        self.assertEqual(found[0].ends_on.day, 31)
        self.assertIsNone(found[1].ends_on)

    def test_codes_tied_to_the_coupon_website_and_expired_boxes_are_left_out(self):
        grabon, guru = rs.SOURCES[:2]
        now = timezone.now()
        found = [rs.Found(c, "x") for c in ("GRABX15", "GBHK", "SITE38GRB", "GONHK", "MYNTRASAVE")]
        self.assertEqual([f.code for f in rs.pick(found, now, grabon)], ["MYNTRASAVE"])
        found = [rs.Found(c, "x") for c in ("GURUNHK", "CGUHK", "CZ10", "NEW15")]
        self.assertEqual([f.code for f in rs.pick(found, now, guru)], ["NEW15"])
        page = grabon_page(("cp", "OLDCODE", "Ended", "")).replace('data-type="cp"', 'data-type="cp" data-gcpn-type="Expired"', 1)
        self.assertEqual(rs.read_grabon(page), [])

    def test_couponzguru_reads_coupons_only(self):
        found = rs.read_couponzguru(couponzguru_page(("coupon", "EORS10", "Extra 10% Off", f"25 Dec {NEXT_YEAR}"),
                                                     ("deal", "PREMIUM10", "Polo deal", f"Dec 20, {NEXT_YEAR}")))
        self.assertEqual([(f.code, f.ends_on.day) for f in found], [("EORS10", 25)])

    def test_pick_drops_expired_placeholders_repeats_and_keeps_the_first_ten(self):
        now = timezone.now()
        found = [rs.Found("OLD10", "ended", now - timedelta(days=1)), rs.Found("TEMPLATE", "placeholder"),
                 rs.Found("GET DEAL", "not a code"), rs.Found("SAVE1", "first"), rs.Found("SAVE1", "again")]
        found += [rs.Found(f"CODE{i}", f"code {i}") for i in range(20)]
        picked = rs.pick(found, now)
        self.assertEqual(picked[0].code, "SAVE1")
        self.assertEqual(len(picked), rs.PER_STORE)
        self.assertNotIn("OLD10", [f.code for f in picked])


class AgentRunTests(TestCase):
    """run() with the websites' pages served from memory."""

    def setUp(self):
        self.pages = {
            "https://www.grabon.in/myntra-coupons/": grabon_page(
                ("cp", "MYNTRA300", "Extra Rs 300 OFF", f"Dec 31, {NEXT_YEAR} (THU)"),
                ("cp", "MYNTRASAVE", "25% off first order", "")),
            "https://www.couponzguru.com/myntra-coupons/": couponzguru_page(
                ("coupon", "MYNTRASAVE", "First order 25% off", f"20 Dec {NEXT_YEAR}"),  # the same code again
                ("coupon", "EORS10", "Extra 10% Off", f"25 Dec {NEXT_YEAR}")),
        }

    def _run(self):
        with mock.patch.object(rs, "fetch", side_effect=lambda url: self.pages.get(url)):
            return rs.run(sources=rs.SOURCES[:2], stores=["myntra"], pause=0)

    def test_codes_are_saved_once_for_india_with_the_shop_link(self):
        report = self._run()
        self.assertEqual((report["added"], report["updated"]), (3, 1))  # MYNTRASAVE found twice, saved once
        rows = {o.code: o for o in RewardOffer.objects.all()}
        self.assertEqual(sorted(rows), ["EORS10", "MYNTRA300", "MYNTRASAVE"])
        r = rows["MYNTRA300"]
        self.assertEqual((r.brand, r.countries, r.link, r.source, r.is_active),
                         ("Myntra", "IN", "https://www.myntra.com", "GrabOn", True))
        self.assertEqual(r.source_url, "https://www.grabon.in/myntra-coupons/")
        self.assertEqual(r.ends_at.date().isoformat(), f"{NEXT_YEAR}-12-31")
        self.assertEqual(report["sites"]["GrabOn"], {"pages": 1, "failed": [], "codes": 2})

    def test_running_again_adds_no_duplicates(self):
        self._run()
        report = self._run()
        self.assertEqual(report["added"], 0)
        self.assertEqual(RewardOffer.objects.count(), 3)

    def test_a_code_gone_from_every_page_is_switched_off_and_comes_back_when_seen_again(self):
        self._run()
        self.pages["https://www.grabon.in/myntra-coupons/"] = grabon_page(("cp", "MYNTRASAVE", "25% off", ""))
        self.assertEqual(self._run()["switched_off"], 1)
        self.assertFalse(RewardOffer.objects.get(code="MYNTRA300").is_active)
        self.pages["https://www.grabon.in/myntra-coupons/"] = grabon_page(("cp", "MYNTRA300", "Back again", ""))
        self._run()
        self.assertTrue(RewardOffer.objects.get(code="MYNTRA300").is_active)

    def test_a_page_that_cant_be_read_changes_nothing(self):
        self._run()
        self.pages.clear()  # both websites down today
        report = self._run()
        self.assertEqual(report["switched_off"], 0)
        self.assertEqual(report["sites"]["GrabOn"]["failed"], ["myntra"])
        self.assertEqual(RewardOffer.objects.filter(is_active=True).count(), 3)

    def test_codes_added_by_hand_are_never_changed(self):
        RewardOffer.objects.create(brand="Myntra", code="MYNTRA300", title="Our own deal", description="Typed in")
        self._run()
        mine = RewardOffer.objects.get(code="MYNTRA300")
        self.assertEqual((mine.title, mine.source, mine.countries), ("Our own deal", "", ""))
        self.assertEqual(RewardOffer.objects.filter(code="MYNTRA300").count(), 1)

    def test_codes_show_on_the_rewards_page_for_india(self):
        from . import rewards

        self._run()
        self.assertEqual(sorted(o.code for o in rewards.for_country(rewards.current_offers(), "IN")),
                         ["EORS10", "MYNTRA300", "MYNTRASAVE"])
        self.assertEqual(rewards.for_country(rewards.current_offers(), "DE"), [])

    def test_the_command_prints_a_report(self):
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        with mock.patch.object(rs, "fetch", side_effect=lambda url: self.pages.get(url)), \
                mock.patch.object(rs, "PAUSE_SECONDS", 0):
            call_command("fetch_reward_codes", "--store", "myntra", stdout=out)
        self.assertIn("GrabOn: 1 pages read, 2 codes", out.getvalue())
        self.assertIn("Added 3, updated 1, switched off 0", out.getvalue())


def atolls_voucher(code, title, shop="Very", slug="very.co.uk", kind=0, ends=f"{NEXT_YEAR}-12-31T23:59:59.000Z",
                   starts="2026-01-01T00:00:00.000Z", exclusive=False) -> dict:
    return {"idPool": f"{shop}-{code}-{title}", "voucherType": kind, "code": code, "title": title, "endTime": ends,
            "startTime": starts, "exclusiveVoucher": exclusive, "published": True,
            "retailer": {"name": shop, "landingPage": {"url": slug}}}


def atolls_page(*vouchers: dict) -> str:
    """A Pepper / CupoNation page: its data comes as self.__next_f.push([1, "…"]) pieces, split anywhere."""
    import json

    data = "0:" + json.dumps({"offers": [{"voucher": v} for v in vouchers]})
    half = len(data) // 2
    return "".join(f"<script>self.__next_f.push([1,{json.dumps(part)}])</script>" for part in (data[:half], data[half:]))


class AtollsReaderTests(TestCase):
    def test_reads_codes_and_skips_deals_unique_exclusive_future_and_other_shops(self):
        page = atolls_page(atolls_voucher("NEW20", "20% off fashion"),
                           atolls_voucher(None, "Up to 60% off sale", kind=1),
                           atolls_voucher("Unique Codes", "One per visitor", kind=5),
                           atolls_voucher("HUKD15", "Our own code", exclusive=True),
                           atolls_voucher("LATER10", "Starts next year", starts=f"{NEXT_YEAR}-06-01T00:00:00.000Z"),
                           atolls_voucher("XEXOY", "10% off kitchen"),
                           atolls_voucher("OTHER5", "Another shop", shop="Argos", slug="argos"))
        found = rs.read_atolls(page)
        self.assertEqual([(f.code, f.brand) for f in found], [("NEW20", "Very"), ("XEXOY", "Very")])
        self.assertEqual(found[0].ends_on.date().isoformat(), f"{NEXT_YEAR}-12-31")

    def test_main_page_gives_the_shops_in_order_once_each(self):
        page = atolls_page(atolls_voucher("A1", "x", shop="Very", slug="very.co.uk"),
                           atolls_voucher("B1", "x", shop="OTTO", slug="otto-de"),
                           atolls_voucher("A2", "x", shop="Very", slug="very.co.uk"))
        self.assertEqual(rs.atolls_shops(page), ["very.co.uk", "otto-de"])
        self.assertEqual(rs.atolls_shops("<html>no data</html>"), [])

    def test_shop_link_only_when_the_page_address_names_the_shop(self):
        self.assertEqual(rs.shop_link("very.co.uk"), "https://very.co.uk")
        self.assertEqual(rs.shop_link("otto-de"), "https://www.otto.de")
        self.assertEqual(rs.shop_link("the-iconic-coupon"), "")
        self.assertEqual(rs.shop_link("coupon-codes/target"), "")

    def test_referral_codes_plain_words_and_the_websites_own_codes_are_left_out(self):
        site = next(s for s in rs.SOURCES if s.name == "CupoNation BR")
        found = [rs.Found(c, "x") for c in ("bensaraa1218", "Newsletter", "Siehe Details", "cuponation20dez",
                                            "CuponationPJ30", "Comeback10", "NIKE20")]
        self.assertEqual([f.code for f in rs.pick(found, timezone.now(), site)], ["Comeback10", "NIKE20"])

    def test_spot_reads_real_codes_of_the_pages_shop_and_lists_shops(self):
        import json

        def offer(i, code, shop="Nike", route="/nike", key="code", exclusive=False):
            return {"offer": {"id": str(i), "headline": f"Offer {i}", "code": code, "isExclusive": exclusive,
                              "offerType": {"key": key}, "merchant": {"name": shop, "route": route}}}

        data = "1:" + json.dumps([offer(1, "APP15"), offer(2, "No Code Required"), offer(3, "SALE", key="sale"),
                                  offer(4, "MINE10", exclusive=True), offer(5, "ADI10", "Adidas", "/adidas"),
                                  offer(6, "NIKE20"), offer(7, "AIR12", "AirAsia", "/airasia.com")])
        page = f"<script>self.__next_f.push([1,{json.dumps(data)}])</script>"
        self.assertEqual([(f.code, f.brand) for f in rs.read_spot(page)], [("APP15", "Nike"), ("NIKE20", "Nike")])
        self.assertEqual(rs.spot_shops(page), ["nike", "adidas", "airasia.com"])

    def test_coupon_network_reads_the_pages_shop_and_keeps_its_own_codes(self):
        def btn(code, title, store="Noon", slug="noon", kind="open", tag="div"):
            return (f'<{tag} class="coupon-code-button" id="b" data-code="{code}" data-id="1" data-title="{title}" '
                    f'data-url= "https://coupon.bh/out/coupon/1" data-store="{store}" '
                    f'data-store-url="https://coupon.bh/{slug}" data-coupon-type={kind} data-button-label=>')

        page = "".join([btn("SWW1", "15% off best sellers"), btn("CBH", "Extra 20% off"), btn("", "Sale", kind="no_coupon"),
                        btn("NEW10", "10% off first order", tag="a"), btn("OMD21", "10% off", "Level Shoes", "levelshoes")])
        found = rs.read_couponnet(page)
        self.assertEqual([(f.code, f.brand) for f in found], [("SWW1", "Noon"), ("CBH", "Noon"), ("NEW10", "Noon")])
        bahrain = next(s for s in rs.SOURCES if s.name == "Coupon.bh")
        self.assertEqual(bahrain.country, "BH")
        self.assertEqual([f.code for f in rs.pick(found, timezone.now(), bahrain)], ["SWW1", "CBH", "NEW10"])
        self.assertEqual(rs.couponnet_shops(page), ["noon", "levelshoes"])

    def test_every_country_website_has_a_known_country(self):
        from . import deal_sites

        for s in rs.SOURCES:
            self.assertIn(s.country, deal_sites.COUNTRIES, s.name)


def atolls_offer(code, title, shop="Kiwoko", slug="cupon-kiwoko", kind="code", ends=f"{NEXT_YEAR}-01-08T22:59:00Z",
                 url="http://www.kiwoko.com/", **extra) -> dict:
    return {"idPool": f"{shop}-{code}-{title}", "type": kind, "code": code, "title": title, "endTime": ends,
            "isExclusive": False, "isExpired": False,
            "retailer": {"name": shop, "rlpUrl": slug, "merchantUrl": url}, **extra}


class AtollsOfferReaderTests(TestCase):
    """The other layout (Radins, Kortingscode.nl, FOCUS Gutscheine, CupoNation UK/ES/SE/MX)."""

    def test_shop_page_codes_even_when_the_data_row_follows_a_text_row_on_the_same_line(self):
        import json

        row = ["$", "$L1", None, {"page": {"vouchers": [
            atolls_offer("BIENVENIDO15", "15% off"), atolls_offer(None, "Sale", kind="deal"),
            atolls_offer("MINE10", "Only here", isExclusive=True), atolls_offer("OLD10", "Ended", isExpired=True),
            atolls_offer("Unique Codes", "One each"), atolls_offer("NODATE5", "No end date", ends=""),
            atolls_offer("OTHER5", "Another shop", shop="Temu", slug="cupon-temu")]}}]
        data = 'a5:T9,<p>x\n  }a6:' + json.dumps(row) + "\n"
        page = f"<script>self.__next_f.push([1,{json.dumps(data)}])</script>"
        site = next(s for s in rs.SOURCES if s.name == "CupoNation ES")
        found = rs.pick(site.read(page), timezone.now(), site)
        self.assertEqual([(f.code, f.brand, f.link) for f in found],
                         [("BIENVENIDO15", "Kiwoko", "https://www.kiwoko.com/"), ("NODATE5", "Kiwoko", "https://www.kiwoko.com/")])
        self.assertEqual(found[0].ends_on.date().isoformat(), f"{NEXT_YEAR}-01-08")
        self.assertIsNone(found[1].ends_on)

    def test_main_page_gives_the_shops_in_order_once_each(self):
        import json

        data = {"props": {"widgets": [{"vouchers": [atolls_offer("A1", "x"), atolls_offer("B1", "x", "LG", "code-promo/lg/"),
                                                    atolls_offer("A2", "y")]}]}}
        page = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'
        self.assertEqual(rs.atolls_offer_shops(page), ["cupon-kiwoko", "code-promo/lg/"])
        self.assertEqual(rs.atolls_offer_shops("<html>no data</html>"), [])

    def test_a_tracking_link_is_never_used_as_the_shops_address(self):
        self.assertEqual(rs._own_site("https://www.awin1.com/cread.php?awinmid=1"), "")
        self.assertEqual(rs._own_site("https://mercadolibre.com/sec/33ieS8g"), "")
        self.assertEqual(rs._own_site(None), "")
        self.assertEqual(rs._own_site("https://www.lg.com/fr"), "https://www.lg.com/fr")


class KouponakisReaderTests(TestCase):
    """Greece (Kouponakis.gr)."""

    def setUp(self):
        self.site = next(s for s in rs.SOURCES if s.name == "Kouponakis.gr")

    def _page(self, *offers):
        import json

        rows = "".join(f"{i + 30:x}:{json.dumps(o, ensure_ascii=False, separators=(',', ':'))}\n" for i, o in enumerate(offers))
        half = len(rows) // 2  # the website cuts its data in the middle of an offer
        return "".join(f"<script>self.__next_f.push([1,{json.dumps(part)}])</script>" for part in (rows[:half], rows[half:]))

    def _offer(self, number, code, shop="Notino", slug="notino", **extra):
        return {"id": str(number), "slug": f"offer-{number}", "storeSlug": slug, "storeName": shop, "badges": "$1f",
                "title": f"Κουπόνι {shop}: -15%", "code": code, "type": "code" if code else "offer", "status": "active",
                "startsAt": None, "expiresAt": f"{NEXT_YEAR}-01-03T23:59:59+02:00", "storeUrl": f"https://www.{slug}.gr/", **extra}

    def test_shop_page_gives_the_working_codes_under_their_own_shop(self):
        page = self._page(self._offer(1, "SALE"), self._offer(2, None), self._offer(3, "OLD20", status="expired"),
                          self._offer(4, "SOON20", startsAt=f"{NEXT_YEAR}-06-01T00:00:00+02:00"),
                          self._offer(5, "θα λάβετε στο εμαιλ σας"), self._offer(6, "NODATE5", expiresAt=None),
                          self._offer(7, "LRI20", "La Redoute", "laredoute"), self._offer(1, "SALE"),
                          self._offer(8, "KUPLIO13"), self._offer(9, "E78E91A0"))
        found = rs.pick(self.site.read(page), timezone.now(), self.site)
        self.assertEqual([(f.code, f.brand, f.link) for f in found],
                         [("SALE", "Notino", "https://www.notino.gr/"), ("NODATE5", "Notino", "https://www.notino.gr/"),
                          ("LRI20", "La Redoute", "https://www.laredoute.gr/")])
        self.assertEqual((found[0].title, found[0].ends_on.date().isoformat()), ("Κουπόνι Notino: -15%", f"{NEXT_YEAR}-01-03"))
        self.assertIsNone(found[1].ends_on)

    def test_main_page_gives_shops_with_a_working_code_first(self):
        page = self._page(self._offer(1, None, "Temu", "temu"), self._offer(2, "SALE"), self._offer(3, None),
                          self._offer(4, "OLD", "Wolt", "wolt", status="expired"))
        self.assertEqual(rs.kouponakis_shops(page), ["notino", "temu", "wolt"])
        self.assertEqual(rs.kouponakis_shops("<html>no data</html>"), [])

    def test_only_people_in_greece_see_the_codes(self):
        from . import rewards

        pages = {self.site.index: self._page(self._offer(1, "SALE")), self.site.url("notino"): self._page(self._offer(1, "SALE"))}
        with mock.patch.object(rs, "fetch", side_effect=pages.get):
            rs.run(sources=[self.site], pause=0)
        self.assertEqual((rewards._code("Greece"), rewards._code("gr")), ("GR", "GR"))
        self.assertEqual([o.code for o in rewards.for_country(rewards.current_offers(), "GR")], ["SALE"])
        self.assertEqual(rewards.for_country(rewards.current_offers(), "IN"), [])


class KuponcodeReaderTests(TestCase):
    """Poland (KuponCode.pl): one page with every shop's codes."""

    def setUp(self):
        self.site = next(s for s in rs.SOURCES if s.name == "KuponCode.pl")

    def _card(self, code, shop="Maczfit", checked=None, until="", source="strona sklepu", tag=""):
        checked = checked or timezone.now().strftime("%d.%m.%Y")
        until = f'<span class="tg tg-valid" data-until="{until}">Ważne do {until}</span>' if until else ""
        button = f'<button type="button" class="copy" data-code="{code}">Kopiuj kod</button>' if code else ""
        return (f'<article class="cp">{tag}{until}<a class="cp-store" href="/kod-rabatowy/x/">{shop}</a>'
                f'<p class="cp-title"><a href="/kod-rabatowy/x/">35% taniej &amp; więcej</a></p>{button}'
                f'<p class="cp-src">Odczyt <span class="mono">{checked}</span>, {source}</p></article>')

    def _found(self, *cards):
        return rs.pick(self.site.read("".join(cards)), timezone.now(), self.site)

    def test_reads_every_shops_codes_with_their_last_day(self):
        found = self._found(self._card("HEJ35", until=f"31.12.{NEXT_YEAR}"), self._card("SANTA", "SFD"), self._card(""),
                            self._card("OLD20", until="01.01.2020"))
        self.assertEqual([(f.code, f.brand, f.title) for f in found],
                         [("HEJ35", "Maczfit", "35% taniej & więcej"), ("SANTA", "SFD", "35% taniej & więcej")])
        self.assertEqual((found[0].ends_on.date().isoformat(), found[1].ends_on), (f"{NEXT_YEAR}-12-31", None))

    def test_partner_codes_and_ones_not_checked_lately_are_left_out(self):
        self.assertEqual(self._found(self._card("PART10", source="kod z programu partnerskiego"),
                                     self._card("AD10", tag='<span class="tg tg-ad">Reklama</span>'),
                                     self._card("STALE10", checked="01.01.2020")), [])

    def test_more_codes_than_on_a_shop_page_are_kept_and_only_poland_sees_them(self):
        from . import rewards

        page = "".join(self._card(f"KOD{i}", "SFD") for i in range(20))
        with mock.patch.object(rs, "fetch", side_effect={"https://kuponcode.pl/kody-rabatowe/": page}.get):
            report = rs.run(sources=[self.site], pause=0)
        self.assertEqual((report["added"], report["sites"]["KuponCode.pl"]["failed"]), (20, []))
        shown = rewards.for_country(rewards.current_offers(), "PL")
        self.assertEqual((len(shown), rewards._offer(shown[0], "PL")["link"]), (20, "https://sklep.sfd.pl"))
        self.assertEqual(rewards.for_country(rewards.current_offers(), "GB"), [])


class AtollsRunTests(TestCase):
    """run() for two countries' websites with their pages served from memory."""

    def setUp(self):
        self.uk = rs.Source("hotukdeals", "GB", "https://www.hotukdeals.com/vouchers/{slug}", rs.read_atolls,
                            index="https://www.hotukdeals.com/vouchers")
        self.de = rs.Source("mydealz", "DE", "https://www.mydealz.de/gutscheine/{slug}", rs.read_atolls,
                            index="https://www.mydealz.de/gutscheine")
        self.pages = {
            self.uk.index: atolls_page(atolls_voucher("X", "x", shop="Very", slug="very.co.uk")),
            "https://www.hotukdeals.com/vouchers/very.co.uk": atolls_page(atolls_voucher("NEW20", "20% off"),
                                                                          atolls_voucher("TEMU30", "30% off", shop="Very")),
            self.de.index: atolls_page(atolls_voucher("X", "x", shop="Very", slug="very-de")),
            "https://www.mydealz.de/gutscheine/very-de": atolls_page(atolls_voucher("TEMU30", "30% Rabatt", slug="very-de")),
        }

    def _run(self, sources=None):
        with mock.patch.object(rs, "fetch", side_effect=lambda url: self.pages.get(url)):
            return rs.run(sources=sources or [self.uk, self.de], pause=0)

    def test_codes_are_saved_for_the_websites_country_and_shared_codes_get_both(self):
        report = self._run()
        self.assertEqual(report["sites"]["hotukdeals"], {"pages": 1, "failed": [], "codes": 2})
        new20 = RewardOffer.objects.get(code="NEW20")
        self.assertEqual((new20.brand, new20.countries, new20.link, new20.source),
                         ("Very", "GB", "https://very.co.uk", "hotukdeals"))
        self.assertEqual(sorted(RewardOffer.objects.get(code="TEMU30").countries.split(",")), ["DE", "GB"])
        from . import rewards

        self.assertEqual(sorted(o.code for o in rewards.for_country(rewards.current_offers(), "GB")), ["NEW20", "TEMU30"])
        self.assertEqual([o.code for o in rewards.for_country(rewards.current_offers(), "DE")], ["TEMU30"])
        self.assertEqual(rewards.for_country(rewards.current_offers(), "IN"), [])

    def test_each_country_keeps_the_title_from_its_own_website(self):
        from . import rewards

        def seen(country):
            return {o["code"]: o["title"] for o in (rewards._offer(o, country) for o in
                                                    rewards.for_country(rewards.current_offers(), country))}

        for _day in range(2):  # the next day's run doesn't mix them up either
            self._run()
            self.assertEqual(seen("GB")["TEMU30"], "30% off")
            self.assertEqual(seen("DE")["TEMU30"], "30% Rabatt")
        # Saved before each country had its own title: the shared one shows until the next run.
        RewardOffer.objects.filter(code="TEMU30").update(titles=None)
        self.assertEqual(seen("GB")["TEMU30"], "30% Rabatt")
        self._run()
        self.assertEqual((seen("GB")["TEMU30"], seen("DE")["TEMU30"]), ("30% off", "30% Rabatt"))

    def test_amounts_with_too_many_decimals_are_tidied(self):
        self.assertEqual(rs._tidy_amounts("QAR 111.64 Off on Orders Over QAR 1,005.7640"),
                         "QAR 111.64 Off on Orders Over QAR 1,005.76")
        for title in ("BHD 1.250 off", "QAR 2,616.33 off", "Hemat Rp 100.000"):
            self.assertEqual(rs._tidy_amounts(title), title)

    def test_a_code_gone_in_one_country_is_switched_off_without_touching_another_countrys(self):
        self._run()
        RewardOffer.objects.create(brand="Very", code="DEONLY", title="x", countries="DE", source="mydealz",
                                   last_seen_at=timezone.now() - timedelta(days=1))
        self.pages["https://www.hotukdeals.com/vouchers/very.co.uk"] = atolls_page(atolls_voucher("NEW20", "20% off"))
        report = self._run(sources=[self.uk])
        self.assertEqual(report["switched_off"], 1)  # TEMU30 isn't on the UK page today; the German row stays on
        self.assertTrue(RewardOffer.objects.get(code="DEONLY").is_active)
        self.assertEqual(RewardOffer.objects.filter(is_active=True).count(), 2)

    def _drop_very_from_the_main_page(self):
        self.pages[self.uk.index] = atolls_page(atolls_voucher("X", "x", shop="Boots", slug="boots.com"))
        self.pages["https://www.hotukdeals.com/vouchers/boots.com"] = atolls_page(
            atolls_voucher("BOOTS5", "5 off", shop="Boots", slug="boots.com"))

    def test_a_shop_no_longer_popular_is_still_checked_every_day(self):
        self._run(sources=[self.uk])
        yesterday = timezone.now() - timedelta(days=1)
        RewardOffer.objects.update(last_seen_at=yesterday)
        self._drop_very_from_the_main_page()
        self.pages["https://www.hotukdeals.com/vouchers/very.co.uk"] = atolls_page(atolls_voucher("NEW20", "20% off"))
        report = self._run(sources=[self.uk])
        self.assertEqual((report["sites"]["hotukdeals"]["pages"], report["switched_off"]), (2, 1))
        self.assertGreater(RewardOffer.objects.get(code="NEW20").last_seen_at, yesterday)
        self.assertFalse(RewardOffer.objects.get(code="TEMU30").is_active)  # gone from its shop's page

    def test_a_shop_page_that_now_shows_another_shop_adds_nothing(self):
        self._run(sources=[self.uk])
        self._drop_very_from_the_main_page()
        self.pages["https://www.hotukdeals.com/vouchers/very.co.uk"] = atolls_page(
            atolls_voucher("OTHER1", "x", shop="Argos", slug="argos.co.uk"))
        self._run(sources=[self.uk])
        self.assertFalse(RewardOffer.objects.filter(code="OTHER1").exists())

    def test_expired_and_long_unseen_codes_are_switched_off_but_not_after_one_missed_day(self):
        now = timezone.now()

        def row(code, seen_hours, ends=None, source="mydealz"):
            RewardOffer.objects.create(brand="Gone", code=code, title="x", countries="DE", source=source, ends_at=ends,
                                       last_seen_at=now - timedelta(hours=seen_hours) if source else None)

        row("EXPIRED", 1, now - timedelta(hours=1))
        row("ONEDAY", 24)
        row("TWODAYS", 48)
        row("BYHAND", 0, now - timedelta(days=1), source="")
        active = lambda: sorted(RewardOffer.objects.filter(brand="Gone", is_active=True).values_list("code", flat=True))
        self.assertEqual(self._run(sources=[self.uk])["switched_off"], 1)  # one website: the others' codes stay
        self.assertEqual(active(), ["BYHAND", "ONEDAY", "TWODAYS"])
        with mock.patch.object(rs, "SOURCES", [self.uk, self.de]), \
                mock.patch.object(rs, "fetch", side_effect=lambda url: self.pages.get(url)):
            self.assertEqual(rs.run(pause=0)["switched_off"], 1)
        self.assertEqual(active(), ["BYHAND", "ONEDAY"])

    def test_a_main_page_that_cant_be_read_changes_nothing(self):
        self._run()
        del self.pages[self.uk.index]
        report = self._run(sources=[self.uk])
        self.assertEqual(report["sites"]["hotukdeals"]["failed"], ["main page"])
        self.assertEqual(report["switched_off"], 0)
        self.assertEqual(RewardOffer.objects.filter(is_active=True).count(), 2)

    def test_the_command_can_run_one_website(self):
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        with mock.patch.object(rs, "fetch", side_effect=lambda url: self.pages.get(url)), \
                mock.patch.object(rs, "PAUSE_SECONDS", 0), mock.patch.object(rs, "SOURCES", [self.uk, self.de]):
            call_command("fetch_reward_codes", "--source", "hotukdeals", stdout=out)
        self.assertIn("hotukdeals: 1 pages read, 2 codes", out.getvalue())
        self.assertNotIn("GrabOn", out.getvalue())
