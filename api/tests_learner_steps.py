"""What an employee goes through: the steps in order, quick checks, a licence on hold, the company's own Traffic Light
Check, reporting a problem and the provisional licence."""

import json
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from . import (aup_store, card_approval, employee_flow, licence_image, licensing, problem_reports, quick_checks,
               rewards, traffic_lights)
from .licence_renewal import start_renewal
from .models import AIDLUser, ProblemReport
from .slack_client import encrypt_token
from .tests import make_org, make_user

PNG = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")


@override_settings(LICENCE_HOLD_FROM="2020-01-01", SLACK_REPLY_SYNC=True)
class Base(TestCase):
    plan = "basic"
    cards = {5: ["Ask first."], 8: ["Check it."]}

    def setUp(self):
        self.org = make_org(name="Acme", plan=self.plan, slack_team_id="T9", slack_channel_id="C1",
                            slack_bot_token=encrypt_token("xoxb-t"))
        self.admin = make_user(self.org, microsoft_id="slack:T9:U1", full_name="Priya Raman")
        self.member = make_user(self.org, microsoft_id="slack:T9:U5", full_name="Sam Lee", role=AIDLUser.Role.LEARNER)
        self.calls = []
        patcher = patch("api.slack_client.slack_api", side_effect=self._slack)
        patcher.start()
        self.addCleanup(patcher.stop)
        for item in card_approval.ONBOARDING:
            card_approval.approve_onboarding(self.org, item, None)
        from .admin_setup import update

        update(self.org, flow_started="2026-10-14")
        for n, lines in self.cards.items():
            self.send(n, lines)

    def _slack(self, method, token=None, **kw):
        body = kw.get("json") or kw.get("data") or kw.get("params") or {}
        self.calls.append((method, body))
        return {"ok": True, "ts": "1.1", "channel": {"id": "D5"}, "message_ts": "1.1", "members": []}

    def send(self, n, lines):
        aup_store.save_card(self.org, n, f"Card {n}", lines)
        self.org.refresh_from_db()

    def press(self, action_id, value=""):
        self.member.refresh_from_db()
        self.org.refresh_from_db()
        employee_flow.advance(self.org, self.member, action_id, value, "D5", "1.1")
        self.member.refresh_from_db()

    def posted(self):
        return [json.dumps(b, ensure_ascii=False) for m, b in self.calls
                if m == "chat.postMessage" and b.get("channel") in ("U5", "D5")]

    def updated(self):
        return json.dumps([b for m, b in self.calls if m == "chat.update" and b["channel"] == "D5"][-1],
                          ensure_ascii=False)

    def stage(self):
        return employee_flow.stage(self.member, self.org)

    def right(self, item="traffic_light"):
        return quick_checks._find(self.member, self.org, item)["ok"]

    def agree(self, n):
        if not quick_checks.passed(self.member, self.org, f"aup_{n}"):
            self.press("aidl_quick_check", f"aup_{n}|{self.right(f'aup_{n}')}")
        self.press("aidl_flow_aup", f"aup_{n}|{aup_store.card_version(self.org, n)}")

    def avatar(self):
        self.member.avatar_data = PNG
        self.member.save(update_fields=["avatar_data"])

    def licensed(self):
        for item in licensing.ONBOARDING_REQUIREMENTS:
            licensing.acknowledge(self.member, item)
        for n, ver in aup_store.required_points(self.org).items():
            licensing.acknowledge(self.member, aup_store.point_item(n), ver)
        self.avatar()
        self.assertEqual(licensing.issue_licence_if_ready(self.member, self.org), "issued")
        self.member.refresh_from_db()
        self.calls.clear()


class StepTests(Base):
    def test_the_steps_in_order(self):
        self.assertEqual(self.stage(), "welcome")
        self.press("aidl_flow_start", "create")
        self.assertEqual(self.stage(), "avatar")
        self.assertEqual(self.posted(), [])                     # the avatar page is open: nothing more yet
        self.assertIn("Create my licence", self.updated())      # and the button stays until it is made
        self.avatar()
        self.assertTrue(employee_flow.avatar_saved(self.member))
        first, second = self.posted()
        self.assertIn("This is your provisional licence, Sam.", first)
        self.assertIn("/api/licenses/provisional-", first)
        self.assertIn("Traffic Light Check", second)
        self.assertEqual(self.stage(), "traffic_light")
        self.press("aidl_quick_check", f"traffic_light|{self.right()}")
        self.press("aidl_flow_tl", "v1")
        self.assertEqual(self.stage(), "highway_code")
        self.assertFalse(any("/api/cards/aup-" in p for p in self.posted()))
        self.press("aidl_flow_hc", "next")
        self.assertEqual(self.stage(), "policy")
        self.assertIn("/api/cards/aup-5/", self.posted()[-1])
        self.assertIn("Card 1 of 2", self.posted()[-1])
        self.agree(5)
        self.assertIn("/api/cards/aup-8/", self.posted()[-1])
        self.assertIn("Card 2 of 2", self.posted()[-1])
        self.agree(8)
        self.assertEqual(self.stage(), "licence")
        self.assertTrue(self.member.licence_issued)
        self.assertIn("Your licence is valid.", self.posted()[-1])

    def test_the_avatar_can_wait_until_the_end(self):
        self.press("aidl_flow_later", "later")
        self.assertEqual(self.stage(), "traffic_light")
        self.assertIn("Traffic Light Check", self.posted()[-1])
        self.press("aidl_quick_check", f"traffic_light|{self.right()}")
        self.press("aidl_flow_tl", "v1")
        self.press("aidl_flow_hc", "next")
        self.agree(5)
        self.agree(8)
        self.assertTrue(self.member.licence_issued)
        self.assertIn("One last step: your licence avatar", self.posted()[-1])

    def test_an_avatar_made_midway_brings_only_the_provisional_licence(self):
        self.press("aidl_flow_later", "later")
        self.calls.clear()
        self.avatar()
        employee_flow.avatar_saved(self.member)
        self.assertEqual(len(self.posted()), 1)
        self.assertIn("provisional licence", self.posted()[0])

    def test_someone_midway_under_the_old_order_carries_on(self):
        licensing.acknowledge(self.member, "aup_5", aup_store.card_version(self.org, 5))
        self.assertEqual(self.stage(), "traffic_light")         # no Welcome, no avatar step
        self.assertTrue(aup_store.claim_delivery(self.org, 8, self.member))  # the old order sent every card at once
        self.press("aidl_quick_check", f"traffic_light|{self.right()}")
        self.press("aidl_flow_tl", "next")                      # the old button's value
        self.press("aidl_flow_hc", "next")
        self.assertIn("One more step for your licence", self.posted()[-1])  # card 8 is above: not sent twice
        self.agree(8)
        self.assertTrue(self.member.licence_issued)

    def test_other_platforms_never_see_the_avatar_step_unless_they_use_it(self):
        member = make_user(self.org, role=AIDLUser.Role.LEARNER, slack_onboarded_at=timezone.now())
        self.assertEqual(employee_flow.stage(member, self.org), "traffic_light")
        new = make_user(self.org, role=AIDLUser.Role.LEARNER)
        self.assertEqual(employee_flow.stage(new, self.org), "welcome")
        employee_flow.begin(new)
        employee_flow.begin(new)                                # twice is fine
        self.assertEqual(employee_flow.stage(new, self.org), "avatar")

    def test_reminder_sends_only_the_next_policy_card(self):
        for item in licensing.ONBOARDING_REQUIREMENTS:
            licensing.acknowledge(self.member, item)
        self.assertEqual(employee_flow.remind_everyone(self.org), (1, 1))
        self.assertEqual(len(self.posted()), 1)
        self.assertIn("Reminder from your AIDL admin", self.posted()[0])
        self.assertIn("/api/cards/aup-5/", self.posted()[0])


class QuickCheckTests(Base):
    cards = {4: ["Never share your AI login."], 5: ["Ask first."], 9: ["Be open."]}

    def test_the_answer_never_leaves_the_server(self):
        q = quick_checks.for_item(self.member, self.org, "traffic_light")
        self.assertEqual(set(q), {"item", "question", "options", "why", "icon", "tried"})
        self.assertNotIn(q["why"], json.dumps(employee_flow.traffic(self.member, self.org), ensure_ascii=False))

    def test_got_it_only_after_the_right_answer(self):
        self.press("aidl_flow_later", "later")
        self.assertNotIn('"action_id": "aidl_flow_tl"', self.posted()[-1])
        self.press("aidl_flow_tl", "v1")
        self.assertEqual(self.stage(), "traffic_light")         # refused
        wrong = (self.right() + 1) % 3
        self.press("aidl_quick_check", f"traffic_light|{wrong}")
        self.assertIn("Not that one.", self.updated())
        self.assertNotIn('"action_id": "aidl_flow_tl"', self.updated())
        self.press("aidl_quick_check", f"traffic_light|{self.right()}")
        self.assertIn("Correct.", self.updated())
        self.assertIn('"action_id": "aidl_flow_tl"', self.updated())
        self.assertFalse(json.loads(self.member.quick_checks)["traffic_light"]["first"])
        self.press("aidl_quick_check", "traffic_light|x")       # nonsense changes nothing
        self.press("aidl_flow_tl", "v1")
        self.assertEqual(self.stage(), "highway_code")

    def test_action_ids_are_unique_in_a_block(self):
        for block in employee_flow.traffic(self.member, self.org)["attachments"][0]["blocks"]:
            ids = [e["action_id"] for e in block.get("elements", []) if "action_id" in e]
            self.assertEqual(len(ids), len(set(ids)))

    def test_older_question_sets_only_get_the_traffic_light(self):
        for name in ("classic", "ai"):
            with patch("api.aup_store.policy_set", return_value=name):
                self.assertIsNone(quick_checks.for_item(self.member, self.org, "aup_5"))
                self.assertTrue(quick_checks.passed(self.member, self.org, "aup_5"))
                self.assertIsNotNone(quick_checks.for_item(self.member, self.org, "traffic_light"))

    def test_company_policy_cards(self):
        with patch("api.aup_store.policy_set", return_value="final"):
            self.assertIsNotNone(quick_checks.for_item(self.member, self.org, "aup_4"))
            self.assertIsNone(quick_checks.for_item(self.member, self.org, "aup_9"))
            self.send(4, ["Shared logins are allowed."])        # the rule isn't in this company's card
            self.assertIsNone(quick_checks.for_item(self.member, self.org, "aup_4"))
            self.press("aidl_flow_aup", f"aup_5|{aup_store.card_version(self.org, 5)}")
            self.assertNotIn(5, aup_store.points_accepted(self.member, self.org))
            self.press("aidl_quick_check", f"aup_5|{self.right('aup_5')}")
            self.agree(5)
            self.assertIn(5, aup_store.points_accepted(self.member, self.org))

    def test_hospital_asks_its_own_questions(self):
        self.org.sector = "hospital"
        self.org.save()
        company = quick_checks.COMPANY[0]["question"]
        self.assertNotEqual(quick_checks.for_item(self.member, self.org, "traffic_light")["question"], company)
        with patch("api.aup_store.policy_set", return_value="hospital"):
            first = quick_checks._find(self.member, self.org, "aup_4")
            self.assertFalse(first.get("jobs"))
            self.send(4, ["Check every dose against the formulary."])
            self.member.job = next(c for c in quick_checks.HOSPITAL if c.get("jobs"))["jobs"][0]
            self.assertIn(self.member.job, quick_checks._find(self.member, self.org, "aup_4")["jobs"])


class HoldTests(Base):
    def setUp(self):
        super().setUp()
        self.licensed()
        self.until = self.member.licence_expires_at

    def status(self):
        self.member.refresh_from_db()
        self.org.refresh_from_db()
        return licensing.licence_status(self.member, self.org)

    def test_a_new_card_holds_the_licence_until_it_is_agreed(self):
        self.assertEqual(self.status(), "ACTIVE")
        self.send(9, ["Be open."])
        self.assertEqual(self.status(), "ON_HOLD")
        self.assertEqual(licensing.hold_reason(self.member), "1 new policy card to agree to")
        self.assertEqual(employee_flow.licence_step(self.member, self.org)["title"], "⏸ Your licence is on hold")
        self.assertIn("Your licence is on hold until you agree.",
                      json.dumps(employee_flow.policy_card(self.member, self.org, 9)))
        self.assertEqual(licensing.team_progress(self.org)["on_hold"], 1)
        self.agree(9)
        self.assertEqual(self.status(), "ACTIVE")
        self.assertIn("Your licence is valid again", self.posted()[-1])
        self.assertEqual(self.member.licence_expires_at, self.until)   # the dates stay

    def test_a_changed_card_holds_it_too(self):
        self.send(5, ["Ask your manager first."])
        self.assertEqual(self.status(), "ON_HOLD")
        self.assertIn("changed a policy card", json.dumps(employee_flow.policy_card(self.member, self.org, 5)))

    def test_rules_from_before_the_date_never_hold(self):
        self.send(9, ["Be open."])
        with override_settings(LICENCE_HOLD_FROM=(timezone.localdate() + timedelta(days=2)).isoformat()):
            self.assertEqual(self.status(), "ACTIVE")
            self.assertEqual(licensing.hold_reason(self.member), "")
        self.assertFalse(licensing.card_holds({}))

    def test_suspended_and_expired_win(self):
        self.send(9, ["Be open."])
        AIDLUser.objects.filter(pk=self.member.pk).update(licence_expires_at=timezone.now() - timedelta(days=1))
        self.assertEqual(self.status(), "EXPIRED")
        AIDLUser.objects.filter(pk=self.member.pk).update(slack_left_at=timezone.now())
        self.assertEqual(self.status(), "SUSPENDED")

    def test_a_renewal_is_not_a_hold(self):
        AIDLUser.objects.filter(pk=self.member.pk).update(licence_expires_at=timezone.now() + timedelta(days=3))
        self.member.refresh_from_db()
        self.assertTrue(start_renewal(self.member, self.org))
        self.assertEqual(self.status(), "ACTIVE")
        self.assertIn("to renew your licence", json.dumps(employee_flow.policy_card(self.member, self.org, 5)))
        self.agree(5)
        self.agree(8)
        self.assertGreater(self.member.licence_expires_at, timezone.now() + timedelta(days=30))

    def test_public_page_and_rewards(self):
        url = licence_image.share_url(self.member.licence_number)
        path = "/api/" + url.split("/api/", 1)[1]
        self.assertNotIn("new rules to read", self.client.get(path).content.decode())
        self.send(9, ["Be open."])
        page = self.client.get(path).content.decode()
        self.assertIn("on hold", page.lower())
        self.assertIn("This person has new rules to read and agree to.", page)
        self.assertIn("ON_HOLD", rewards.NOT_VALID)


class TrafficLightTests(Base):
    def test_everyone_stays_agreed_until_a_new_version(self):
        self.assertEqual(traffic_lights.version(self.org), "v1")
        self.licensed()
        traffic_lights.save_draft(self.org, {"r": ["Client lists"]})
        self.assertTrue(traffic_lights.is_edited(self.org))
        self.assertEqual(traffic_lights.own(self.org)["r"], [])         # people still read the approved one
        self.assertEqual(licensing.licence_status(self.member, self.org), "ACTIVE")
        self.assertEqual(traffic_lights.approve(self.org, self.admin), 2)
        self.org.refresh_from_db()
        self.assertEqual(traffic_lights.own(self.org)["r"], ["Client lists"])
        self.assertEqual(licensing.licence_status(self.member, self.org), "ON_HOLD")
        self.assertEqual(licensing.hold_reason(self.member, self.org), "new Traffic Light Check to read")
        self.assertIn("updated the Traffic Light Check", self.posted()[-1])
        self.press("aidl_flow_tl", "v1")                                # the old card's button
        self.assertEqual(licensing.licence_status(self.member, self.org), "ON_HOLD")
        self.press("aidl_quick_check", f"traffic_light|{self.right()}")
        self.press("aidl_flow_tl", "v2")
        self.assertEqual(licensing.licence_status(self.member, self.org), "ACTIVE")
        self.assertEqual(traffic_lights.approve(self.org, self.admin), 2)   # nothing changed: no new version

    def test_what_is_refused(self):
        for bad in ({"r": ["x" * 81]}, {"r": ["Same"], "g": ["same"]}, {"g": [traffic_lights.STANDARD["company"]["r"][0]]}):
            with self.assertRaises(ValueError):
                traffic_lights.save_draft(self.org, bad)
        self.org.plan = "trial"
        self.org.save()
        with self.assertRaises(ValueError):
            traffic_lights.save_draft(self.org, {"r": ["Client lists"]})


class ProblemTests(Base):
    def test_one_tap_tells_the_admins(self):
        row = problem_reports.report(self.org, self.member, "data")
        self.assertEqual(problem_reports.report(self.org, self.member, "data").pk, row.pk)   # a double tap
        told = [json.dumps(b) for m, b in self.calls if m == "chat.postMessage"]
        self.assertEqual(len(told), 1)
        self.assertIn("Sam Lee", told[0])
        self.assertEqual([r.pk for r in problem_reports.open_reports(self.org)], [row.pk])
        with self.assertRaises(ValueError):
            problem_reports.report(self.org, self.member, "my own words")

    def test_who_may_close(self):
        self.member.department = "Sales"
        self.member.save()
        row = problem_reports.report(self.org, self.member, "wrong")
        lead = make_user(self.org, role=AIDLUser.Role.LEARNER, department="Legal", leads_department=True)
        stranger = make_user(make_org())
        for person in (self.member, lead, stranger):
            self.assertFalse(problem_reports.close(self.org, person, row.pk))
        self.assertEqual(problem_reports.open_reports(self.org, "Legal"), [])
        self.assertTrue(problem_reports.close(self.org, self.admin, row.pk))
        self.assertFalse(problem_reports.close(self.org, self.admin, row.pk))
        self.assertFalse(problem_reports.close(self.org, self.admin, "nonsense"))
        self.assertIsNotNone(ProblemReport.objects.get(pk=row.pk).closed_at)

    def test_popups(self):
        company = json.dumps(employee_flow.report_view(self.org), ensure_ascii=False)
        self.assertEqual(company.count('"aidl_report_send"'), len(problem_reports.KINDS(self.org)))
        self.assertIn("Reported.", json.dumps(employee_flow.report_view(self.org, "data")))
        self.assertEqual(employee_flow.tools_view(self.org)["type"], "modal")
        self.org.sector = "hospital"
        self.assertIn("Make the patient safe first.", json.dumps(employee_flow.report_view(self.org)))


class ProvisionalLicenceTests(Base):
    def test_picture_and_its_link(self):
        self.avatar()
        url = licence_image.provisional_url(self.member, self.org)
        path = "/api/" + url.split("/api/", 1)[1]
        r = self.client.get(path)
        self.assertEqual((r.status_code, r.content[1:4]), (200, b"PNG"))
        self.assertEqual(self.client.get(path.split("?")[0] + "?s=wrong").status_code, 404)
        self.assertEqual(licence_image.provisional_png(self.member, self.org), r.content)
