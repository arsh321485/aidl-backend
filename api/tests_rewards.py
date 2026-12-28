"""Tests for rewards for licence holders (rewards.py, models.RewardOffer)."""

from datetime import timedelta
from urllib.parse import parse_qs, urlparse

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from . import avatar, rewards, shop_sites
from .models import AIDLUser, RewardOffer
from .tests import make_org, make_user

FRONT = "https://site.example"
BACK = "https://api.example"


def licensed(org, **kwargs) -> AIDLUser:
    """A learner whose licence is active for another 30 days."""
    return make_user(org, role=AIDLUser.Role.LEARNER, licence_issued=True, licence_number="AIDL-1234-5678",
                     licence_issued_at=timezone.now(), licence_expires_at=timezone.now() + timedelta(days=30),
                     full_name="Ada Learner", **kwargs)


class ShopLinkTests(SimpleTestCase):
    """The "Use it on …" link of a code whose coupon website doesn't say where the shop is (shop_sites.py)."""

    def _link(self, country, **row):
        return rewards._offer(RewardOffer(**{"title": "x", "code": "X1", "source": "Coupon.bh", **row}), country)["link"]

    def test_each_country_gets_its_own_shop_and_else_the_main_one(self):
        self.assertEqual(self._link("BH", brand="Bath & Body Works"), "https://www.bathandbodyworks.com.bh")
        self.assertEqual(self._link("KW", brand="Bath and body works"), "https://www.bathandbodyworks.com.kw")
        self.assertEqual(self._link("BH", brand="AliExpress"), "https://www.aliexpress.com")
        self.assertEqual(self._link("BH", brand="Amazon"), "")  # only Egypt's is known: never another country's shop
        self.assertEqual(self._link("BH", brand="A new shop"), "")

    def test_a_saved_link_and_the_teams_own_offers_stay_as_they_are(self):
        self.assertEqual(self._link("BH", brand="AliExpress", link="https://shop.example"), "https://shop.example")
        self.assertEqual(self._link("BH", brand="AliExpress", source=""), "")

    def test_every_website_is_a_plain_https_address_without_tracking(self):
        for name, sites in shop_sites.SITES.items():
            for url in sites.values():
                self.assertRegex(url, r"^https://[a-z0-9.-]+(/[a-z/]*)?$", name)


@override_settings(FRONTEND_URL=FRONT, BACKEND_URL=BACK)
class RewardsTests(TestCase):
    def setUp(self):
        self.org = make_org()
        self.member = licensed(self.org)

    def _token_from_start(self, member) -> str:
        """Open the licence message's link and return the token the website gets."""
        url = urlparse(rewards.start_url(member))
        self.assertEqual(f"{url.scheme}://{url.netloc}", BACK)
        resp = self.client.get(url.path + "?" + url.query)
        self.assertEqual(resp.status_code, 302)
        target = urlparse(resp["Location"])
        self.assertEqual(f"{target.scheme}://{target.netloc}{target.path}", f"{FRONT}/rewards")
        return parse_qs(target.query)["token"][0]

    def _get(self, token):
        return self.client.get("/api/rewards/", {"token": token})

    def test_link_from_the_licence_message_opens_the_rewards_page_signed_in(self):
        token = self._token_from_start(self.member)
        data = self._get(token).json()
        self.assertEqual((data["name"], data["licence_status"], data["licence_number"]),
                         ("Ada Learner", "ACTIVE", "AIDL-1234-5678"))

    def test_a_link_that_was_changed_goes_to_the_error_page(self):
        url = urlparse(rewards.start_url(self.member))
        other = make_user(self.org)
        forged = url.query.replace(str(self.member.pk), str(other.pk))
        for query in (forged, f"u={self.member.pk}&s=wrong", ""):
            resp = self.client.get(url.path + "?" + query)
            self.assertEqual(resp["Location"], f"{FRONT}/rewards?error=link")

    def test_bad_expired_or_other_tokens_are_refused(self):
        self.assertEqual(self._get("nonsense").status_code, 401)
        self.assertEqual(self._get(avatar._token(self.member)).status_code, 401)  # an avatar token isn't a rewards one
        old = timezone.now() - timedelta(hours=rewards.TOKEN_HOURS + 1)
        with self.settings():
            import jwt
            from django.conf import settings

            expired = jwt.encode({"sub": str(self.member.pk), "type": "rewards", "iat": old,
                                  "exp": old + timedelta(hours=rewards.TOKEN_HOURS)}, settings.JWT_SECRET, algorithm="HS256")
        self.assertEqual(self._get(expired).status_code, 401)
        AIDLUser.objects.filter(pk=self.member.pk).update(is_active=False)  # removed from AIDL
        self.assertEqual(self._get(rewards._token(self.member)).status_code, 401)

    def test_an_active_licence_sees_the_current_offers_in_order(self):
        now = timezone.now()
        RewardOffer.objects.create(brand="Canva", title="3 months Pro", code="AIDLCANVA", link="https://canva.example",
                                   sort_order=2)
        RewardOffer.objects.create(brand="Notion", title="Plus plan", code="AIDLNOTION", sort_order=1,
                                   description="New workspaces only.", ends_at=now + timedelta(days=3))
        RewardOffer.objects.create(brand="Off", title="switched off", code="X1", is_active=False)
        RewardOffer.objects.create(brand="Old", title="ended", code="X2", ends_at=now - timedelta(minutes=1))
        RewardOffer.objects.create(brand="Soon", title="not started", code="X3", starts_at=now + timedelta(days=1))
        RewardOffer.objects.create(brand="Started", title="started", code="AIDLSTART", sort_order=3,
                                   starts_at=now - timedelta(days=1))

        offers = self._get(rewards._token(self.member)).json()["offers"]
        self.assertEqual([o["code"] for o in offers], ["AIDLNOTION", "AIDLCANVA", "AIDLSTART"])
        notion = offers[0]
        self.assertEqual((notion["brand"], notion["title"], notion["description"], notion["link"]),
                         ("Notion", "Plus plan", "New workspaces only.", ""))
        self.assertIsNotNone(notion["ends_at"])
        self.assertIsNone(offers[1]["ends_at"])

    def test_no_codes_without_a_valid_licence(self):
        RewardOffer.objects.create(brand="Canva", title="3 months Pro", code="AIDLCANVA")
        learner = make_user(self.org, role=AIDLUser.Role.LEARNER)  # still doing the cards
        expired = licensed(self.org)
        AIDLUser.objects.filter(pk=expired.pk).update(licence_expires_at=timezone.now() - timedelta(days=1))
        suspended = licensed(self.org)
        AIDLUser.objects.filter(pk=suspended.pk).update(slack_left_at=timezone.now())  # left the channel
        for person, state in ((learner, "NOT_ISSUED"), (expired, "EXPIRED"), (suspended, "SUSPENDED")):
            data = self._get(rewards._token(person)).json()
            self.assertEqual(data["licence_status"], state)
            self.assertEqual(data["offers"], [])
            self.assertEqual(data["message"], rewards.NOT_VALID[state])
            self.assertNotIn("AIDLCANVA", str(data))
        self.assertEqual(len(self._get(rewards._token(self.member)).json()["offers"]), 1)

    def test_offers_are_the_same_for_every_organization(self):
        RewardOffer.objects.create(brand="Canva", title="3 months Pro", code="AIDLCANVA")
        school = make_org(name="A school")
        for person in (self.member, licensed(school)):
            self.assertEqual([o["code"] for o in self._get(rewards._token(person)).json()["offers"]], ["AIDLCANVA"])

    def test_codes_by_country(self):
        RewardOffer.objects.create(brand="Meesho", title="Rs 100 off", code="MEESHO100", countries="IN")
        RewardOffer.objects.create(brand="Zalando", title="10% off", code="ZAL10", countries="DE,IT")
        RewardOffer.objects.create(brand="Canva", title="3 months Pro", code="AIDLCANVA")  # every country
        token = rewards._token(self.member)

        def codes(country):
            data = self.client.get("/api/rewards/", {"token": token, "country": country}).json()
            return data, sorted(o["code"] for o in data["offers"])

        data, india = codes("IN")
        self.assertEqual(india, ["AIDLCANVA", "MEESHO100"])
        self.assertEqual((data["country"], data["country_name"]), ("IN", "India"))
        self.assertNotIn("countries", data)  # no list to pick from any more
        self.assertEqual(data["deal_sites"][0]["name"], "GrabOn")  # India's own sites first
        self.assertTrue(any(s["name"] == "PayPal Honey" for s in data["deal_sites"]))  # then every country's
        self.assertEqual(codes("it")[1], ["AIDLCANVA", "ZAL10"])
        _, unknown = codes("XX")  # not a country we know: only the codes for every country
        self.assertEqual(unknown, ["AIDLCANVA"])

    def test_country_from_the_website_sign_up_when_the_page_sends_none(self):
        RewardOffer.objects.create(brand="Meesho", title="Rs 100 off", code="MEESHO100", countries="IN")
        AIDLUser.objects.filter(pk=self.member.pk).update(country="India")
        data = self._get(rewards._token(self.member)).json()
        self.assertEqual((data["country"], [o["code"] for o in data["offers"]]), ("IN", ["MEESHO100"]))

    def test_the_sign_up_country_wins_over_the_browser_guess(self):
        RewardOffer.objects.create(brand="Meesho", title="Rs 100 off", code="MEESHO100", countries="IN")
        AIDLUser.objects.filter(pk=self.member.pk).update(country="India")
        data = self.client.get("/api/rewards/", {"token": rewards._token(self.member), "country": "DE"}).json()
        self.assertEqual((data["country"], [o["code"] for o in data["offers"]]), ("IN", ["MEESHO100"]))

    def test_country_from_the_company_policy_setup_when_the_person_has_none(self):
        from . import aup_store

        org = self.org
        RewardOffer.objects.create(brand="Noon", title="10% off", code="NOON10", countries="BH")
        aup_store.save_company(org, ["Bahrain"], "Education")
        data = self.client.get("/api/rewards/", {"token": rewards._token(self.member), "country": "IN"}).json()
        self.assertEqual((data["country"], [o["code"] for o in data["offers"]]), ("BH", ["NOON10"]))
        aup_store.save_company(org, ["Bahrain", "India"], "Education")  # several: the browser's guess decides
        data = self.client.get("/api/rewards/", {"token": rewards._token(self.member), "country": "IN"}).json()
        self.assertEqual(data["country"], "IN")

    def test_admin_saves_ticked_countries(self):
        from .admin import RewardOfferForm

        form = RewardOfferForm(data={"brand": "Noon", "title": "10% off", "code": "NOON10", "countries": ["SA", "AE"],
                                     "is_active": True, "sort_order": 0, "description": "", "link": ""})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().countries, "AE,SA")
        self.assertEqual(RewardOfferForm(instance=RewardOffer.objects.get()).initial["countries"], ["AE", "SA"])


@override_settings(FRONTEND_URL=FRONT, BACKEND_URL=BACK)
class RewardsLinkTests(TestCase):
    """The "🎁 Your rewards" link reaches licence holders in Google Workspace (Gmail) and Google Classroom.
    Slack and Teams: tests_screens_parity.py."""

    def setUp(self):
        self.org = make_org(name="Acme")
        self.member = licensed(self.org)
        self.url = rewards.start_url(self.member)

    def test_web_licence_pages_have_rewards(self):
        """The Gmail panel and the Google Classroom / Workspace learner pages build the licence from this context."""
        from integrations.moodle.flow import _licence

        self.assertEqual(_licence(self.member, self.org)["rewards"], self.url)

    def test_no_rewards_button_or_link_once_the_licence_is_not_valid(self):
        from integrations.moodle.flow import _licence

        AIDLUser.objects.filter(pk=self.member.pk).update(licence_expires_at=timezone.now() - timedelta(days=1))
        self.member.refresh_from_db()
        self.assertEqual(_licence(self.member, self.org)["rewards"], "")  # no 🎁 button in the panels

    def test_an_old_link_after_the_licence_expired_opens_no_rewards(self):
        AIDLUser.objects.filter(pk=self.member.pk).update(licence_expires_at=timezone.now() - timedelta(days=1))
        url = urlparse(self.url)
        resp = self.client.get(url.path + "?" + url.query)
        self.assertEqual(resp["Location"], f"{FRONT}/rewards?error=licence")  # no token: the page only says it's locked
