"""Slack and Teams show what Google Classroom shows: rewards on a valid licence, what comes after the last card, the licence
step, the avatar step, the live team list; and each policy question shows its warning and its sentence."""

import json
import re
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from . import admin_home, admin_setup, aup_builder, aup_store, employee_flow, licensing, rewards
from . import policy_cards as pc, policy_cards_slack as pcs
from .models import AIDLUser
from .teams_portal import COOKIE, _session_token
from .tests import make_org, make_user
from .tests_trial import trial_org

LEARNER = AIDLUser.Role.LEARNER
LAST = "⏳ Was this your last card? Your {} comes next, right here."


def _dump(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _client(user=None) -> APIClient:
    client = APIClient()
    if user is not None:
        client.cookies[COOKIE] = _session_token(user)
    return client


class ScreensCase(TestCase):
    def setUp(self):
        self.org = self._org("Harbour Foods", "1")
        self.admin = make_user(self.org, full_name="Priya Shah")
        self.member = make_user(self.org, role=LEARNER, full_name="Jordan Ellis", slack_onboarded_at=timezone.now())
        for target in ("api.teams_channel.dispatch_if_due", "api.teams_channel.deliver_due", "api.card_image.png_for",
                       "api.licence_image.png_for"):
            p = patch(target)
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def _org(name, n):
        org = make_org(name=name, teams_team_id=f"team-{n}", ms_tenant_id=f"tenant-{n}", plan="basic", seats_purchased=20)
        a = aup_store.answers(org)
        for card in (5, 8):
            pc.approve(org, None, card, a, deliver=False)
        from .card_approval import approve_onboarding

        for item in ("traffic_light", "highway_code"):
            approve_onboarding(org, item, None)
        admin_setup.update(org, flow_started=timezone.now().isoformat())
        org.refresh_from_db()
        return org

    def _agree(self, member, *items):
        for item in items:
            if isinstance(item, int):
                licensing.acknowledge(member, aup_store.point_item(item), aup_store.required_points(self.org)[item])
            else:
                licensing.acknowledge(member, item)

    def _finish(self, member, avatar="x"):
        self._agree(member, "traffic_light", "highway_code", 5, 8)
        self.assertEqual(licensing.issue_licence_if_ready(member, self.org), "issued")
        AIDLUser.objects.filter(pk=member.pk).update(avatar_data=avatar)
        member.refresh_from_db()

    def _me(self, member=None) -> str:
        resp = _client(member or self.member).get("/api/teams/app/me/")
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()


class RewardsButtonTests(ScreensCase):
    def _expire(self):
        AIDLUser.objects.filter(pk=self.member.pk).update(licence_expires_at=timezone.now() - timedelta(days=1))
        self.member.refresh_from_db()

    def test_slack_licence_card_and_menu(self):
        self.assertNotIn("rewards", _dump(employee_flow.menu_view(self.member)))
        self._finish(self.member)
        card = employee_flow.licence(self.member, self.org)["attachments"][0]["blocks"]
        row = next(b for b in card if b.get("block_id") == "aidl_licence_more")["elements"]
        self.assertEqual([e["text"]["text"] for e in row], ["🎁 Your rewards", "☰ Menu"])
        self.assertEqual(row[0]["url"], rewards.start_url(self.member))
        first = employee_flow.menu_view(self.member)["blocks"][0]
        self.assertEqual(first["text"]["text"], "*Your rewards*\nVoucher codes for people with a valid licence.")
        self.assertEqual(first["accessory"]["text"]["text"], "🎁 Open rewards")
        self._expire()
        for shown in (employee_flow.licence(self.member, self.org), employee_flow.menu_view(self.member)):
            self.assertNotIn("rewards", _dump(shown))

    def test_teams_page(self):
        self.assertNotIn("Your rewards", self._me())
        self._finish(self.member)
        page = self._me()
        self.assertIn("🎁 Your rewards", page)
        self.assertIn(rewards.start_url(self.member).replace("&", "&amp;"), page)
        self._expire()
        page = self._me()
        self.assertIn("Download licence", page)
        self.assertNotIn("Your rewards", page)


class LastCardAndLicenceStepTests(ScreensCase):
    def test_last_card_line_until_the_licence(self):
        def slack():
            return [_dump(employee_flow.policy_card(self.member, self.org, 5)),
                    _dump(employee_flow.traffic(self.member, self.org)),
                    _dump(employee_flow.highway(self.member, self.org))]

        self.assertTrue(all(LAST.format("licence") in c for c in slack()))
        self.assertEqual(self._me().count(LAST.format("licence")), 1)  # Teams shows one card at a time
        self._finish(self.member)
        self.assertFalse(any("Was this your last card" in c for c in slack()))
        self.assertNotIn("Was this your last card", self._me())

    def _both(self) -> tuple[str, str]:
        return _dump(admin_home.employee_home_blocks(self.member, self.org)), self._me()

    def test_counts_down_and_then_asks_for_the_avatar(self):
        for shown in self._both():
            self.assertIn("🪪 Get your AI Driving Licence", shown)
            self.assertIn("4 cards left. Finish them and your licence appears here by itself.", shown)
        self._agree(self.member, "traffic_light", 5, 8)
        for shown in self._both():
            self.assertIn("1 card left. Finish it and your licence appears here by itself.", shown)
        self._finish(self.member, avatar="")
        home, page = self._both()
        for shown in (home, page):
            self.assertIn("Every card is done. Create your avatar and your licence appears here by itself.", shown)
            self.assertIn("Create my avatar", shown)
        page = _client(self.member).get("/api/teams/app/me/?wait=1").content.decode()
        for text in ("Waiting for your avatar…", "I've made it", "Open the avatar page again",
                     "Make and save your avatar in the other tab, then come back here. Your licence shows by itself."):
            self.assertIn(text, page)
        self._finish_avatar()
        for shown in self._both():
            self.assertNotIn("Get your AI Driving Licence", shown)

    def _finish_avatar(self):
        AIDLUser.objects.filter(pk=self.member.pk).update(avatar_data="x")
        self.member.refresh_from_db()

    def test_nothing_is_promised_without_a_free_seat(self):
        self._agree(self.member, "traffic_light", "highway_code", 5, 8)
        for shown in self._both():
            self.assertIn("licence seats", shown)
            self.assertNotIn("appears here by itself", shown)

    def test_home_tab_before_the_programme_starts_has_no_step(self):
        admin_setup.update(self.org, flow_started="")
        self.org.refresh_from_db()
        self.assertNotIn("Get your AI", _dump(admin_home.employee_home_blocks(self.member, self.org)))


class TeamsLiveEndpointTests(ScreensCase):
    STATUS, LIST = "/api/teams/app/me/status/", "/api/teams/app/admin/team/list/"

    def test_status_is_the_persons_own_and_changes_as_they_go(self):
        client = _client(self.member)
        before = client.get(self.STATUS).json()
        self.assertEqual(set(before), {"state", "avatar"})
        self.assertIn('state = "' + before["state"].replace("-", "\\u002D"), self._me())  # what the page compares with
        self.assertEqual(client.get(self.STATUS).json(), before)
        self._agree(self.member, 5)
        self.assertNotEqual(client.get(self.STATUS).json()["state"], before["state"])
        self._finish(self.member)
        self.assertTrue(client.get(self.STATUS).json()["avatar"])

    def test_status_is_only_for_learners_in_the_programme(self):
        self.assertEqual(_client().get(self.STATUS).status_code, 403)
        self.assertEqual(_client(self.admin).get(self.STATUS).status_code, 403)
        AIDLUser.objects.filter(pk=self.member.pk).update(slack_left_at=timezone.now())
        self.assertEqual(_client(self.member).get(self.STATUS).status_code, 403)

    def test_team_list_is_only_for_this_companys_admins(self):
        other = self._org("Northwind Logistics", "2")
        make_user(other, role=LEARNER, full_name="Lena Fischer")
        self.assertEqual(_client().get(self.LIST).status_code, 403)
        self.assertEqual(_client(self.member).get(self.LIST).status_code, 403)
        slack = make_org(name="Slack Co", slack_team_id="T5")
        self.assertEqual(_client(make_user(slack)).get(self.LIST).status_code, 403)
        page = _client(self.admin).get(self.LIST)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Jordan Ellis")
        self.assertNotContains(page, "Lena Fischer")
        self.assertEqual(_client(self.admin).post(self.LIST).status_code, 405)

    def test_one_line_per_person(self):
        make_user(self.org, role=LEARNER, full_name="Meera Nair")
        sam = make_user(self.org, role=LEARNER, full_name="Sam Okafor", slack_onboarded_at=timezone.now())
        self._agree(sam, "traffic_light", 5, 8)
        self._finish(self.member)
        with patch("api.microsoft_auth.directory_users") as directory:
            html = _client(self.admin).get(self.LIST).content.decode()
        directory.assert_not_called()  # polled: never asks Microsoft
        rows = dict(re.findall(r"<b>([^<]+)</b><small>([^<]+)</small>", html))
        self.assertEqual({k: v.split(", AIDL-")[0] for k, v in rows.items()}, {
            "Jordan Ellis": "Licensed", "Meera Nair": "Not started", "Sam Okafor": "On the Highway Code"})
        self.assertEqual(html, _client(self.admin).get(self.LIST).content.decode())  # redrawn only when it changes


class QuestionCardTests(ScreensCase):
    def _risky(self) -> tuple[int, dict, dict]:
        """An answer with a warning."""
        q = next(q for q in aup_builder.bank(aup_builder.AI)["questions"] if q["type"] == "single" and not q["show_if"]
                 and any(o.get("warn") for o in q["options"]))
        org = make_org(name="New Co", teams_team_id="team-9", ms_tenant_id="tenant-9", plan="basic")
        a = aup_store.answers(org)
        a["answers"][q["id"]] = next(o["id"] for o in q["options"] if o.get("warn"))
        aup_store.save_answers(org, a["answers"], a["fills"], a["tools"])
        org.refresh_from_db()
        return q["section"], q, {"org": org, "a": aup_store.answers(org)}

    @override_settings(POLICY_QUESTION_SET=aup_builder.AI)  # the questions _risky picks from
    def test_slack_shows_the_warning_then_the_sentence(self):
        n, q, x = self._risky()
        blocks = pcs.card_view(x["org"], n, x["a"], {})["blocks"]
        at = next(i for i, b in enumerate(blocks) if b.get("block_id") == f"q|{q['id']}")
        answers, fills = x["a"]["answers"], x["a"]["fills"]
        notes = [b["elements"][0]["text"] for b in blocks[at + 1:] if b["type"] == "context"][:2]
        self.assertEqual(notes, [f"⚠️ *Check this:* {aup_builder.warning(q, answers)}",
                                 f"📝 *Your policy will say:* {aup_builder.clause(q, answers, fills)}"])

    def test_teams_shows_the_warning_and_the_sentence(self):
        from django.utils.html import escape

        with self.settings(POLICY_QUESTION_SET=aup_builder.AI):  # the 14-topic set on the same page
            n, q, x = self._risky()
            page = _client(make_user(x["org"])).get(f"/api/teams/app/admin/policy/{n}/")
        self.assertContains(page, "<b>Check this.</b> " + escape(aup_builder.warning(q, x["a"]["answers"])))
        self.assertContains(page, "<b>Your policy will say</b> "
                            + escape(aup_builder.clause(q, x["a"]["answers"], x["a"]["fills"])))
        self.assertContains(page, "Pick one or add your own")
        numbers = [c["number"] for c in page.context["questions"]]
        self.assertEqual(numbers, list(range(1, len(numbers) + 1)))

    @override_settings(POLICY_QUESTION_SET=aup_builder.AI)
    def test_teams_empty_answers(self):
        org = make_org(name="New Co", teams_team_id="team-9", ms_tenant_id="tenant-9", plan="basic")
        client = _client(make_user(org))
        page = client.post("/api/teams/app/admin/policy/2/", {"q|n2.1": "n2.1.x"})  # own words chosen, nothing typed
        self.assertContains(page, "Answer this to write the sentence.")
        self.assertContains(page, "Type your own")
        page = client.post("/api/teams/app/admin/policy/1/", {"q|n1.1": "n1.1.a"})
        self.assertContains(page, "Nothing. You can leave this empty.")

    def test_every_slack_topic_stays_within_slacks_limits(self):
        for name in (aup_builder.AI, aup_builder.CLASSIC):
            with self.settings(POLICY_QUESTION_SET=name):
                org = make_org(name=f"Org {name}", plan="basic")
                a = aup_store.answers(org)
                for q in aup_builder.bank(name)["questions"]:  # the longest screen: everything ticked and typed
                    if q["type"] == "multi":
                        a["answers"][q["id"]] = [o["id"] for o in q["options"]]
                    a["fills"].update({o["id"]: "words " * 20 for o in q["options"]})
                for n in pc.TOPICS:
                    blocks = pcs.card_view(org, n, a, {}, when="day")["blocks"]
                    self.assertLess(len(blocks), 100, (name, n))
                    self.assertEqual(blocks[-1]["block_id"], "aidl_pc_nav", (name, n))
                    ids = [b["block_id"] for b in blocks if b.get("block_id")]
                    self.assertEqual(len(ids), len(set(ids)))
                    for b in blocks:
                        for e in b.get("elements") or []:
                            self.assertLessEqual(len(e["text"]) if b["type"] == "context" else 0, 3000)
                        for o in (b.get("element") or {}).get("options") or []:
                            self.assertLessEqual(len(o["text"]["text"]), 75)


class TrialCopyTests(TestCase):
    def test_numbers_come_from_the_trial_itself(self):
        org = trial_org()
        aup_store.save_company(org, ["India"], "Other")
        slack = _dump(pcs.topics_view(org, {}))
        left = pc.trial_summary(org)["paid"]
        self.assertIn(f"*🔒 Unlock with a paid plan*  ·  {left} more topics", slack)
        self.assertIn("Upgrade to give your team the full AI policy.", slack)
        self.assertNotIn("essentials", slack)
        self.assertIn("topic 1 of 2", pcs.position(org, pc.free_topics(org)[0]))
        self.assertEqual(pcs.position(make_org(name="Paid", plan="basic"), 5), f"point 5 of {aup_store.point_count(org)}")
        self.assertIn("2 of 2 policy cards approved.", self._sent(org))

    def test_teams_numbers_come_from_the_trial_itself(self):
        teams = make_org(name="Teams Co", plan="trial", teams_team_id="team-3", ms_tenant_id="tenant-3")
        s = pc.trial_summary(teams)
        with patch("api.teams_channel.dispatch_if_due"):
            client = _client(make_user(teams))
            page = client.get("/api/teams/app/admin/policy/").content.decode()
            locked = next(n for n in pc.ordered(teams) if pc.is_locked(teams, n))
            paid = client.get(f"/api/teams/app/admin/policy/{locked}/").content.decode()
        self.assertIn(f"0 of {s['free']} policy cards approved", page)
        self.assertIn(f"The other {s['paid']} come with Basic or Advanced.", page)
        self.assertIn(f"The Trial includes {s['free']} cards: ", paid)
        self.assertIn(f"All {s['free'] + s['paid']} policy cards, not just {s['free']}", paid)

    def _sent(self, org) -> str:
        a = aup_store.answers(org)
        for n in pc.free_topics(org):
            pc.approve(org, None, n, a, deliver=False)
        text = _dump(pcs.sent_view(org, n, {}))
        self.assertNotIn("Send as many as you like", text)
        return text
