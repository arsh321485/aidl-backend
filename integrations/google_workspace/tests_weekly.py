"""Weekly plan cards in Google Workspace (weekly.py, addon_weekly.py): the admin's approvals in the
side panel, delivery on the plan's schedule, ✅ Got it, the new-card and reminder emails."""

import json
from datetime import timedelta
from unittest import mock

from django.core import mail as outbox
from django.test import TestCase, override_settings
from django.utils import timezone

from api import card_approval
from api.models import AIDLUser, Organization, PackageDelivery

from . import addon_auth, weekly
from . import tests_addon as base
from .tests_addon import ACTION, SA, _Jwks, event


@override_settings(BACKEND_URL="http://backend.test")
@mock.patch.dict("os.environ", {"GOOGLE_ADDON_SERVICE_ACCOUNT": SA})
@mock.patch.object(addon_auth, "_jwks", _Jwks())
@mock.patch("integrations.google_workspace.google_auth.configured", return_value=True)
@mock.patch("api.card_image.warm")
class WeeklyCardTests(TestCase):
    _home = base.GmailAddonTests._home
    _do = base.GmailAddonTests._do
    _card = base.GmailAddonTests._card
    _admin = base.GmailAddonTests._admin
    _open = base.GmailAddonTests._open

    def _post(self, do, email="asha@acme.com", sub="1", **params):
        resp = self.client.post("/api/google-workspace/addon/action/",
                                json.dumps(event(ACTION, email=email, sub=sub, params={"do": do, **params})),
                                content_type="application/json")
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["renderActions"]["action"]

    def _org(self, plan="basic"):
        self._admin()
        org = Organization.objects.get()
        org.plan = plan
        org.save(update_fields=["plan"])
        for item in ("traffic_light", "highway_code"):
            self._do("approve", item=item)
        self._do("start")
        return Organization.objects.get()

    def _licensed(self, email="ben@acme.com", sub="2"):
        self._home(email=email, sub=sub)  # joins
        ben = AIDLUser.objects.get(email=email)
        ben.licence_issued, ben.licence_issued_at = True, timezone.now()
        ben.licence_number, ben.avatar_data = "AIDL-TEST-1", "data:image/png;base64,AAAA"
        ben.licence_expires_at = timezone.now() + timedelta(days=365)
        ben.slack_onboarded_at = timezone.now()
        ben.save()
        from .models import WorkspaceMember

        WorkspaceMember.objects.get_or_create(user_id=str(ben.pk), defaults={"organization_id": ben.organization_id})
        return ben

    # ---------- the admin ----------

    def test_admin_sees_approves_and_skips_weekly_cards(self, *_):
        org = self._org()
        total = len(card_approval.sequence(org))
        self.assertEqual(total, 104)  # Basic: 2 a week for a year
        text = json.dumps(self._open("cards"), ensure_ascii=False)
        self.assertIn("🃏 Weekly cards", text)
        self.assertIn(f"0 of {total}</b> cards approved", text)
        self.assertIn("weekly_approve_all", text)

        listing = self._post("weekly_list", month=1)["navigations"][0]["pushCard"]
        self.assertIn("Month 1 of 12", json.dumps(listing, ensure_ascii=False))
        first = card_approval.sequence(org)[0]
        self.assertIn(first["title"], json.dumps(listing, ensure_ascii=False))
        later = self._post("weekly_list", month=2, nav=1)["navigations"][0]
        self.assertIn("updateCard", later)  # Earlier / Later change the list in place

        view = self._post("weekly_card", no=first["no"])["navigations"][0]["pushCard"]
        self.assertTrue(any("image" in w for s in view["sections"] for w in s["widgets"]))
        self.assertIn('"weekly_approve"', json.dumps(view))
        self.assertIn('"weekly_skip"', json.dumps(view))
        back = self._post("weekly_back", month=1)["navigations"]  # "← Back": Google's field is "pop"
        self.assertEqual(back[0], {"pop": True})
        self.assertIn("Month 1 of 12", json.dumps(back[1]["updateCard"], ensure_ascii=False))

        action = self._post("weekly_approve", no=first["no"])
        self.assertEqual(action["navigations"][0], {"pop": True})  # back to the list
        self.assertIn("approved", action["notification"]["text"])
        self.assertEqual(card_approval.sequence(org)[0]["approval"], card_approval.APPROVED)

        second = card_approval.sequence(org)[1]
        self._post("weekly_skip", no=second["no"])
        self.assertEqual(card_approval.sequence(org)[1]["approval"], card_approval.SKIPPED)
        self._post("weekly_unskip", no=second["no"])
        self.assertEqual(card_approval.sequence(org)[1]["approval"], card_approval.WAITING)

        action = self._post("weekly_approve_month", month=1)
        self.assertIn("month 1", action["notification"]["text"])
        card, notice = self._do("weekly_approve_all")
        self.assertIn("Approved", notice)
        self.assertEqual(card_approval.counts(org)["waiting"], 0)

    def test_employees_cant_approve_weekly_cards(self, *_):
        org = self._org()
        self._licensed()
        no = card_approval.sequence(org)[0]["no"]
        action = self._post("weekly_approve", email="ben@acme.com", sub="2", no=no)
        self.assertIn("Only your AIDL admins", action["notification"]["text"])
        self.assertEqual(card_approval.counts(org)["approved"], 0)

    # ---------- delivery ----------

    def test_cards_arrive_on_the_plans_schedule_one_at_a_time(self, *_):
        org = self._org()
        ben = self._licensed()
        self.assertIsNone(weekly.deliver(ben, org))  # nothing approved: nothing sent
        card_approval.approve_waiting(org, None)

        card = self._card(self._home(email="ben@acme.com", sub="2"))  # opening the panel: card 1 straight away
        text = json.dumps(card, ensure_ascii=False)
        first = card_approval.sequence(org)[0]
        self.assertIn(first["title"], text)
        self.assertIn('"weekly_ack"', text)
        self.assertIsNone(weekly.deliver(ben, org))  # the next one waits for its slot

        _, notice = self._do("weekly_ack", email="ben@acme.com", sub="2", no=first["no"])
        self.assertIn("Got it", notice)
        self.assertEqual(weekly.counts(ben), (1, 1))
        text = json.dumps(self._card(self._home(email="ben@acme.com", sub="2")), ensure_ascii=False)
        self.assertIn("You're all caught up", text)
        self.assertIn("Your next card arrives", text)

        row = weekly.deliver(ben, org, timezone.now() + timedelta(days=4))  # the next Mon / Thu slot
        self.assertIsNotNone(row)
        self.assertEqual(row.card_no, card_approval.sequence(org)[1]["no"])
        self.assertIn(row.post_at.weekday(), (0, 3))
        self.assertEqual(row.post_at.hour, 10)

        weekly.deliver(ben, org, timezone.now() + timedelta(days=60))  # away for weeks: one card, not a pile
        self.assertEqual(PackageDelivery.objects.filter(user_id=str(ben.pk)).count(), 3)

    def test_trial_cards_stop_when_the_trial_ends(self, *_):
        org = self._org(plan="trial")
        from api import trial

        self.assertIsNotNone(trial.window(org))  # the 7-day clock started with the programme
        self.assertEqual(len(card_approval.sequence(org)), 3)
        ben = self._licensed()
        card_approval.approve_waiting(org, None)
        self.assertIsNotNone(weekly.deliver(ben, org))
        self.assertIsNone(weekly.deliver(ben, org, timezone.now() + timedelta(days=30)))

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_the_hourly_job_emails_each_new_card_and_one_reminder(self, *_):
        org = self._org()
        ben = self._licensed()
        card_approval.approve_waiting(org, None)
        outbox.outbox.clear()

        self.assertEqual(weekly.run()["delivered"], 1)
        mails = [m for m in outbox.outbox if m.to == ["ben@acme.com"]]
        self.assertEqual(len(mails), 1)
        title = card_approval.sequence(org)[0]["title"]
        self.assertIn(f"New AIDL card: {title}", mails[0].subject)
        self.assertIn("AIDL icon", mails[0].body)
        self.assertEqual(weekly.run()["delivered"], 0)  # not twice

        later = timezone.now() + timedelta(days=8)
        with mock.patch("integrations.google_workspace.weekly.deliver", return_value=None):
            self.assertEqual(weekly.run(later)["reminded"], 1)
            self.assertEqual(weekly.run(later)["reminded"], 0)  # only one reminder per card
        self.assertTrue(any("Reminder" in m.subject for m in outbox.outbox))

    def test_got_it_from_the_email_link(self, *_):
        from . import links

        org = self._org()
        ben = self._licensed()
        card_approval.approve_waiting(org, None)
        row = weekly.deliver(ben, org)
        go = links.link(ben, f"/api/google-workspace/weekly/ack/?no={row.card_no}").split("backend.test", 1)[1]
        resp = self.client.get(self.client.get(go)["Location"])
        self.assertContains(resp, "Got it")
        self.assertEqual(weekly.counts(ben), (1, 1))
        resp = self.client.get(f"/api/google-workspace/weekly/ack/?no={row.card_no}")
        self.assertContains(resp, "Already done")
