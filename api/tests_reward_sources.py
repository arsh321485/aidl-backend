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
        grabon, guru = rs.SOURCES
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
            return rs.run(stores=["myntra"], pause=0)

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
